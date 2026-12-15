import asyncio
import socket
import subprocess
import websockets
import json
from datetime import datetime
import base64
import os
import requests
import langid
from openai import OpenAI
import config as cfg
import library
import threading
import queue
import numpy as np
import soxr
import audioop
import g711
from openai import AsyncOpenAI
import redis
import time
import uuid
import json
import qrcode
tts_stop_events = {}   # {external_media_port: threading.Event()}
tts_queues = {}      # {external_media_port: Queue()}
tts_workers = {}     # {external_media_port: Thread()}
ulaw_queues = {}
rtp_workers = {}
stt_queues = {}      # external_media_port -> asyncio.Queue
stt_tasks = {}       # external_media_port -> asyncio.Task
user_details = {} #{19450:{"phone":"9979122345","name":"abc"}}

from dotenv import load_dotenv
load_dotenv()

#langchain imports
from langchain.agents import create_agent
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.tools import Tool
from langgraph.checkpoint.memory import InMemorySaver
from langchain.agents.middleware import dynamic_prompt, ModelRequest, before_model, after_model, SummarizationMiddleware
from langgraph.store.memory import InMemoryStore

#internal imports for LLM
from constants import constant
from app_tools import tool
from prompts import prompt
from agent_states import agent_state
from agent_contexts import agent_context
from hooks import hook
from whatsapp import send_message
from db_operations import pass_booking
from helper_functions import helper

import mysql.connector
conn = mysql.connector.connect(
    host=constant.MYSQL_DB_HOST,
    user=constant.MYSQL_DB_USER,
    password=constant.MYSQL_DB_PASS,
    database=constant.MYSQL_DB
)

def generate_booking_qr(booking_id):
    qr_data = {"booking_id": booking_id}
    qr = qrcode.make(json.dumps(qr_data))
    filename = f"qr_{booking_id}.png"
    filename_save = f"/var/www/html/QRCodes/qr_{booking_id}.png"
    qr.save(filename_save)
    return filename

#get your agent state_schema here
state_schema = agent_state.CustomState

#get your agent context_schema here
context_schema = agent_context.Context

#get your system prompt for app
system_prompt=prompt.system_prompt

#get your dynamic system prompt here
dynamic_system_prompt_estimate = prompt.dynamic_system_prompt_estimate

#get your hooks here
log_before_model = hook.log_before_model
log_after_model = hook.log_after_model

#get your tools for app
#tools_pass_booking = [tool.verify_confirm_pass_ticket,tool.send_payment_link]

store = InMemoryStore()

#create your agent here
agent_pass_booking = create_agent(
    model=constant.MODEL,
    #tools=tools_pass_booking,
    store=store,
    #system_prompt=system_prompt,
    checkpointer=InMemorySaver(),
    #state_schema=state_schema,
    context_schema=context_schema,
    middleware=[
        dynamic_system_prompt_estimate,
        log_before_model,
        log_after_model,
        SummarizationMiddleware(
            model=constant.MODEL,
            trigger=("messages",constant.TRIGGER_MESSAGE_COUNT),
            keep=("messages",constant.KEEP_MESSAGE_COUNT)
        )
    ]
    )


#read config parameters
HOST = cfg.BOT_SERVER
PORT = cfg.BOT_PORT
LLM_SERVER = cfg.LLM_SERVER
LLM_PORT = cfg.LLM_PORT
STT_MODEL = cfg.STT_MODEL
TTS_MODEL = cfg.TTS_MODEL
TTS_VOICE = cfg.TTS_VOICE
LANGUAGE_SUPPORT = cfg.LANGUAGE_SUPPORT
TTS_ENGINE = cfg.TTS_ENGINE

#deepgram api key
DEEPGRAM_API_KEY = os.getenv("DEEPGRAM_API_KEY")
SARVAM_API_KEY= os.getenv("SARVAM_API_KEY")

#create openai client on bot server start
client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
current_dir = os.getcwd()
prompt_path = os.path.join(current_dir, "..", "prompts/")

r = redis.Redis(host=cfg.REDIS_HOST, port=cfg.REDIS_PORT, db=0)

client_stt = AsyncOpenAI()

async def stt_worker(external_media_port,external_media_ip):

    queue = stt_queues[external_media_port]

    async with client_stt.realtime.connect(model="gpt-realtime") as conn:

        await conn.session.update(
            session={
                "type": "realtime",
                "audio": {
                    "input": {
                        "format": {
                            "type": "audio/pcmu"
                        },
                        "transcription": {
                            "model": "gpt-4o-mini-transcribe"
                        },
                        "turn_detection": {
                            "type": "server_vad"
                        }
                    }
                }
            }
        )

        async def receiver():
            async for event in conn:

                if event.type == "conversation.item.input_audio_transcription.delta":
                    print("PARTIAL:", event.delta)
                elif event.type == "conversation.item.input_audio_transcription.completed":
                    print("FINAL:", event.transcript)
                    #print(type(event.transcript))
                    transcript = event.transcript
                    if isinstance(transcript, bytes):
                        transcript = transcript.decode("utf-8")

                    if transcript:
                        asyncio.create_task(llm_query(transcript, external_media_port,external_media_ip))
                    else:
                        start_tts(TTS_VOICE, "kindly speak in detail so I can understand, can you please repeat, I can understand English, Hindi and Gujarati languages.", external_media_port,external_media_ip)

                elif event.type == "error":
                    print(event)

        recv_task = asyncio.create_task(receiver())

        try:
            while True:
                audio = await queue.get()
                if audio is None:
                    break

                await conn.input_audio_buffer.append(audio=base64.b64encode(audio).decode("ascii"))
                queue.task_done()
        finally:
            await conn.input_audio_buffer.commit()
            recv_task.cancel()

def rtp_worker(external_media_port,external_media_ip):
    q = ulaw_queues[external_media_port]

    streamer = library.RTPStreamer(
        sock,
        #"127.0.0.1",
        external_media_ip,
        external_media_port
    )

    while True:
        item = q.get()

        if item is None:
            print("STOPPING RTP WORKER")
            break

        streamer.send_ulaw(item)

        q.task_done()

def tts_worker(external_media_port,external_media_ip):
    q = tts_queues[external_media_port]

    while True:
        item = q.get()

        if item is None:
            print("STOPPING TTS WORKER")
            break

        voice, text = item

        event = tts_stop_events.setdefault(
            external_media_port,
            threading.Event()
        )
        event.clear()

        text_to_speech(
            voice,
            text,
            external_media_port,
            external_media_ip,
            event
        )

        q.task_done()
        
def ensure_rtp_worker(external_media_port,external_media_ip):

    if external_media_port not in ulaw_queues:
        ulaw_queues[external_media_port] = queue.Queue()

    if (
        external_media_port not in rtp_workers
        or not rtp_workers[external_media_port].is_alive()
    ):

        worker = threading.Thread(
            target=rtp_worker,
            args=(external_media_port,external_media_ip,),
            daemon=True,
        )

        worker.start()

        rtp_workers[external_media_port] = worker
        
def ensure_tts_worker(external_media_port,external_media_ip):
    if external_media_port not in tts_queues:
        tts_queues[external_media_port] = queue.Queue()

    if (
        external_media_port not in tts_workers
        or not tts_workers[external_media_port].is_alive()
    ):
        worker = threading.Thread(
            target=tts_worker,
            args=(external_media_port,external_media_ip,),
            daemon=True,
        )
        worker.start()
        tts_workers[external_media_port] = worker

async def call_agent(query, external_media_port,external_media_ip):
    #now = datetime.now()
    #print("ENSURE TTS WORKER:", now.strftime("%H:%M:%S"))
    ensure_tts_worker(external_media_port,external_media_ip)

    buffer = ""
    now = datetime.now()
    #print("CALL AGENT:", now.strftime("%H:%M:%S"))
    #print(f"contact_name IN CALL AGENT: {user_details[external_media_port]["contact_name"]}")
    call_id = user_details[external_media_port]["call_id"]
    thread_id = call_id
    caller_number = user_details[external_media_port]["caller_number"]
    user_id = "Prahi"
    contact_name = user_details[external_media_port]["contact_name"]
    phone = user_details[external_media_port]["caller_number"]
    account_id = "asdafsdfs"

    async for event in agent_pass_booking.astream_events(
    {"messages": [HumanMessage(content=query)]},
    {
        "configurable": {"thread_id": thread_id,"user_id": user_id,"user_name": contact_name,"phone": phone,"account_id": account_id}
    },
    context=context_schema(user_name=contact_name),
    version="v2"
):

        if event["event"] == "on_chat_model_stream":
            chunk = event["data"]["chunk"]

            if chunk.content:
                buffer += chunk.content

                if len(buffer) > 70 or buffer.endswith((".", "!", "?")):
                    # now = datetime.now()
                    # print("BUFFER---:", now.strftime("%H:%M:%S"))
                    tts_queues[external_media_port].put(
                        (TTS_VOICE, buffer)
                    )
                    buffer = ""

    if buffer:
        tts_queues[external_media_port].put(
            (TTS_VOICE, buffer)
        )

def start_tts(voice, text_data, external_media_port,external_media_ip):
    event = tts_stop_events.setdefault(
        external_media_port, threading.Event()
    )
    event.clear()

    threading.Thread(
        target=text_to_speech,
        args=(voice, text_data, external_media_port, external_media_ip,event),
        daemon=True
    ).start()
    
def stop_tts(external_media_port):
    event = tts_stop_events.get(external_media_port)

    if event:
        event.set()

    q = tts_queues.get(external_media_port)
    if q:
        while not q.empty():
            try:
                q.get_nowait()
                q.task_done()
            except queue.Empty:
                break

    rtp_q = ulaw_queues.get(external_media_port)
    if rtp_q:
        while not rtp_q.empty():
            try:
                rtp_q.get_nowait()
                rtp_q.task_done()
            except queue.Empty:
                break
            
    stt_q = stt_queues.get(external_media_port)
    if stt_q:
        while not stt_q.empty():
            try:
                stt_q.get_nowait()
                stt_q.task_done()
            except queue.Empty:
                break


#TTS FUNCTION
def text_to_speech(voice, text_data, external_media_port, external_media_ip, stop_event, language_code="gu-IN"):
    ensure_rtp_worker(external_media_port, external_media_ip)
    
    if TTS_ENGINE=="sarvam":
    
        url = "https://api.sarvam.ai/text-to-speech/stream"
        
        headers = {
            "api-subscription-key": SARVAM_API_KEY,
            "Content-Type": "application/json"
        }

        payload = {
            "text": text_data,
            "target_language_code": language_code, # Use "gu-IN" for Gujarati, "hi-IN" for Hindi
            "model": "bulbul:v4-flash",
            "speaker": "shubh_enhi_ads",  # Pass a valid bulbul:v4-flash speaker ID
            "output_audio_codec": "mulaw",
            "speech_sample_rate": 8000,
            "enable_preprocessing": True           # Helps normalize numbers and currency
        }

        buffer = bytearray()

        try:
            with requests.post(
                url,
                headers=headers,
                json=payload,
                stream=True,
                timeout=(10, 60)
            ) as response:

                response.raise_for_status()

                for chunk in response.iter_content(chunk_size=4096):

                    if stop_event.is_set():
                        print("STOPPING SARVAM TTS")
                        break

                    if not chunk:
                        continue

                    buffer.extend(chunk)

                    while len(buffer) >= 160:

                        if stop_event.is_set():
                            break

                        ulaw_packet = bytes(buffer[:160])
                        del buffer[:160]

                        ulaw_queues[external_media_port].put(ulaw_packet)

                # Send the remaining audio, padded with μ-law silence.
                if buffer and not stop_event.is_set():
                    buffer.extend(b'\xff' * (160 - len(buffer)))
                    ulaw_queues[external_media_port].put(bytes(buffer))

        except requests.RequestException as e:
            print(f"Sarvam TTS Error: {e}")
            if e.response is not None:
                print(f"Response details: {e.response.text}")
    elif TTS_ENGINE=="deepgram":
        url = "https://api.deepgram.com/v2/speak"
        params = {
                "model": "flux-meena-en", #"aura-2-thalia-en",
                "encoding": "mulaw",
                "sample_rate": 8000,
                "container": "none"
            }
        headers = {
                "Authorization": f"Token {DEEPGRAM_API_KEY}",
                "Content-Type": "application/json"
            }
        
        payload = {"text": text_data}
        buffer = bytearray()
        
        try:
            with requests.post(
                url,
                params=params,
                headers=headers,
                json=payload,
                stream=True,
                timeout=(10, 60)
                ) as response:
        
                response.raise_for_status()
        
                for chunk in response.iter_content(chunk_size=4096):
        
                    if stop_event.is_set():
                        print("STOPPING DEEPGRAM TTS")
                        break
        
                    if not chunk:
                        continue
        
                    buffer.extend(chunk)
        
                    while len(buffer) >= 160:
        
                        if stop_event.is_set():
                            break
        
                        ulaw_packet = bytes(buffer[:160])
                        del buffer[:160]
        
                        ulaw_queues[external_media_port].put(ulaw_packet)
        
                    # Send the remaining audio, padded with μ-law silence.
                    if buffer and not stop_event.is_set():
                        buffer.extend(b'\xff' * (160 - len(buffer)))
                        ulaw_queues[external_media_port].put(bytes(buffer))
        
        except requests.RequestException as e:
            print(f"Deepgram TTS Error: {e}")
    elif TTS_ENGINE=="openai":
        state = None
        sampler = library.Sampler(24000, 8000)
        
        with client.audio.speech.with_streaming_response.create(
            model=TTS_MODEL,
            voice=voice,
            input=text_data,
            response_format="pcm"
            ) as response:
        
            for chunk in response.iter_bytes(chunk_size=960):
        
                if stop_event.is_set():
                    print("STOPPING TTS")
                    break
        
                #ulaw, state = sampler.pcm24k_to_ulaw(chunk, state)
                    
                # pcm = np.frombuffer(chunk, dtype=np.int16)
                # pcm8 = soxr.resample(pcm,24000,8000)
                # pcm8 = pcm8.astype(np.int16)
                # ulaw = audioop.lin2ulaw(pcm8.tobytes(), 2)
                    
                pcm = np.frombuffer(chunk, dtype=np.int16).astype(np.float32) / 32768.0
                pcm8 = soxr.resample(pcm,24000,8000)
                #pcm8 = pcm8.astype(np.int16)
                #ulaw = audioop.lin2ulaw(pcm8.tobytes(), 2)
                ulaw = g711.encode_ulaw(pcm8)
        
                ulaw_queues[external_media_port].put(ulaw)


#DEEPGRAM TTS FUNCTION
def text_to_speech_deepgram(voice, text_data, external_media_port, external_media_ip,stop_event):

    ensure_rtp_worker(external_media_port,external_media_ip)
    url = "https://api.deepgram.com/v2/speak"
    params = {
        "model": "flux-meena-en", #"aura-2-thalia-en",
        "encoding": "mulaw",
        "sample_rate": 8000,
        "container": "none"
    }
    headers = {
        "Authorization": f"Token {DEEPGRAM_API_KEY}",
        "Content-Type": "application/json"
    }

    payload = {"text": text_data}
    buffer = bytearray()

    try:
        with requests.post(
            url,
            params=params,
            headers=headers,
            json=payload,
            stream=True,
            timeout=(10, 60)
        ) as response:

            response.raise_for_status()

            for chunk in response.iter_content(chunk_size=4096):

                if stop_event.is_set():
                    print("STOPPING DEEPGRAM TTS")
                    break

                if not chunk:
                    continue

                buffer.extend(chunk)

                while len(buffer) >= 160:

                    if stop_event.is_set():
                        break

                    ulaw_packet = bytes(buffer[:160])
                    del buffer[:160]

                    ulaw_queues[external_media_port].put(ulaw_packet)

            # Send the remaining audio, padded with μ-law silence.
            if buffer and not stop_event.is_set():
                buffer.extend(b'\xff' * (160 - len(buffer)))
                ulaw_queues[external_media_port].put(bytes(buffer))

    except requests.RequestException as e:
        print(f"Deepgram TTS Error: {e}")

#OPENAI TTS FUNCTION
def text_to_speech_old(voice, text_data, external_media_port, stop_event):

    ensure_rtp_worker(external_media_port)

    state = None
    sampler = library.Sampler(24000, 8000)

    with client.audio.speech.with_streaming_response.create(
        model=TTS_MODEL,
        voice=voice,
        input=text_data,
        response_format="pcm"
    ) as response:

        for chunk in response.iter_bytes(chunk_size=960):

            if stop_event.is_set():
                print("STOPPING TTS")
                break

            #ulaw, state = sampler.pcm24k_to_ulaw(chunk, state)
            
            # pcm = np.frombuffer(chunk, dtype=np.int16)
            # pcm8 = soxr.resample(pcm,24000,8000)
            # pcm8 = pcm8.astype(np.int16)
            # ulaw = audioop.lin2ulaw(pcm8.tobytes(), 2)
            
            pcm = np.frombuffer(chunk, dtype=np.int16).astype(np.float32) / 32768.0
            pcm8 = soxr.resample(pcm,24000,8000)
            #pcm8 = pcm8.astype(np.int16)
            #ulaw = audioop.lin2ulaw(pcm8.tobytes(), 2)
            ulaw = g711.encode_ulaw(pcm8)

            ulaw_queues[external_media_port].put(ulaw)

async def llm_query(query,external_media_port,external_media_ip):
    await call_agent(query,external_media_port,external_media_ip)

async def handle_voice_stream(websocket):
    print("Call connected to Bot")
    try:
        async for message in websocket:
            message = json.loads(message)
            event = message['event']
            if event=='start':
                call_id = message['start']['callSid']
                stream_id = message['start']['streamSid']
                caller_number = message['start']['from']
                did_number = message['start']['to']
                external_media_port = int(message['start']['external_media_port'])
                external_media_ip = message['start']['external_media_ip']
                if caller_number=="101":
                    contact_name = "Prahi"
                else:
                    contact_name = "Dear,"
                user_details[external_media_port] = {"call_id":call_id,"caller_number":caller_number,"did_number":did_number,"contact_name":contact_name}
                
                #create queue for STT - write audio to the queue
                stt_queues[external_media_port] = asyncio.Queue()
                #create STT worker channel wise
                stt_tasks[external_media_port] = asyncio.create_task(stt_worker(external_media_port,external_media_ip))
            elif event=='media':
                call_id = message['media']['callSid']
                payload = message['media']['payload']
                external_media_port = int(message['media']['external_media_port'])
                decoded_audio = base64.b64decode(payload)
                if external_media_port in stt_queues:
                    #write audio on the STT queue for the channel(call)
                    await stt_queues[external_media_port].put(decoded_audio)
            elif event=='talk_start':
                call_id = message['talk_start']['callSid']
                external_media_port = int(message['talk_start']['external_media_port'])
                #interrupt handling (when caller starts speaking - stopping Bot reply)
                stop_tts(external_media_port)
            elif event=='talk_end':
                call_id = message['talk_end']['callSid']
                external_media_port = int(message['talk_end']['external_media_port'])
            elif event=='stop':
                call_id = message['stop']['callSid']
                #await websocket.close()
                print("Stop:"+call_id)
                if external_media_port in ulaw_queues:
                    ulaw_queues[external_media_port].put(None)

                if external_media_port in tts_queues:
                    tts_queues[external_media_port].put(None)
                    
                print("workers stopped")
    except websockets.exceptions.ConnectionClosed:
        pass
    except Exception as e:
        print(f"Unhandled server error: {e}")
    finally:
        print("Call disconnected")
        #await websocket.close()

async def main():
    async with websockets.serve(handle_voice_stream, HOST, PORT):
        print(f"Bot Server running on ws://{HOST}:{PORT}")
        await asyncio.Future()  # run forever

if __name__ == "__main__":
    asyncio.run(main())