import asyncio
import socket
import time
#import subprocess
import websockets
import json
#from datetime import datetime
import base64
import os
from pathlib import Path
import requests
#import langid
from openai import OpenAI
import config as cfg
import library
import threading
import queue
import numpy as np
import soxr
#import audioop
import g711
from openai import AsyncOpenAI
from sarvamai import AsyncSarvamAI, RealtimeAudioInput, RealtimeEnd
import redis
#import time
#import uuid
import json
import qrcode
from websocket_manager import ws_manager
import logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s"
)
logger = logging.getLogger(__name__)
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

#read config parameters
HOST = cfg.BOT_SERVER
PORT = cfg.BOT_PORT
STT_MODEL = cfg.STT_MODEL
TTS_MODEL = cfg.TTS_MODEL
TTS_VOICE = cfg.TTS_VOICE
TTS_ENGINE = cfg.TTS_ENGINE
STT_ENGINE = cfg.STT_ENGINE
LLM_ENGINE = cfg.LLM_ENGINE

#langchain imports
from langchain.agents import create_agent
from langchain_sarvam import ChatSarvam
#from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.messages import HumanMessage
from langchain_core.tools import Tool
from langgraph.checkpoint.memory import InMemorySaver
#from langchain.agents.middleware import dynamic_prompt, ModelRequest, before_model, after_model, SummarizationMiddleware
from langchain.agents.middleware import SummarizationMiddleware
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
#from helper_functions import helper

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
#state_schema = agent_state.CustomState

#get your agent context_schema here
context_schema = agent_context.Context

#get your dynamic system prompt here
dynamic_system_prompt_estimate = prompt.dynamic_system_prompt_estimate

#get your hooks here
log_before_model = hook.log_before_model
log_after_model = hook.log_after_model

#get your tools for app
tools = [tool.send_quotation,tool.handoff]

store = InMemoryStore()

# Ensure SARVAM_API_KEY is loaded in your environment
sarvam_model = ChatSarvam(
    model="sarvam-105b-conversations",  # Use "sarvam-105b-conversations" for lower-latency voice/chat turns
    temperature=0.2,
    max_tokens=256,      # Prevents silent truncation
)

# Optional: use a faster/cheaper model for background summarization
summary_model = ChatSarvam(
    model="sarvam-105b-conversations",
    temperature=0.0,
    max_tokens=256,
)

#create your agent here
if LLM_ENGINE=="sarvam":
    logger.info("CREATING SARVAM AGENT---")
    agent_pass_booking = create_agent(
    model=sarvam_model,
    tools=tools,
    store=store,
    # system_prompt=system_prompt,
    checkpointer=InMemorySaver(),
    # state_schema=state_schema,
    context_schema=context_schema,
    middleware=[
        dynamic_system_prompt_estimate,
        log_before_model,
        log_after_model,
        # SummarizationMiddleware(
        #     model=summary_model,
        #     trigger=("messages", constant.TRIGGER_MESSAGE_COUNT),
        #     keep=("messages", constant.KEEP_MESSAGE_COUNT),
        # ),
    ],
)
elif LLM_ENGINE=="openai":
    logger.info("CREATING OPENAI AGENT---")
    agent_pass_booking = create_agent(
        model=constant.MODEL,
        tools=tools,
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

#deepgram api key
DEEPGRAM_API_KEY = os.getenv("DEEPGRAM_API_KEY")
SARVAM_API_KEY= os.getenv("SARVAM_API_KEY")

#create openai client on bot server start
client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
# current_dir = os.getcwd()
# prompt_path = os.path.join(current_dir, "..", "prompts/")

prompt_dir = Path(__file__).resolve().parent.parent / "prompts"

r = redis.Redis(host=cfg.REDIS_HOST, port=cfg.REDIS_PORT, db=0)

client_stt = AsyncOpenAI()
sarvam_client = AsyncSarvamAI(api_subscription_key=SARVAM_API_KEY)

async def stt_worker(external_media_port, external_media_ip):
    if STT_ENGINE=="sarvam":
        queue = stt_queues[external_media_port]
        sarvam_client = AsyncSarvamAI(api_subscription_key=SARVAM_API_KEY)
        
        async with sarvam_client.speech_to_text_realtime_streaming.connect(
            model="saaras:v4",
            language_code="gu-IN",
            stream_type="fast",
            encoding="mulaw",
            sample_rate=8000,
            endpointing="vad",
            silence_duration_ms=500,
            min_speech_duration_ms=200
        ) as conn:

            logger.info("Sarvam STT connected for port %s",external_media_port)

            async def receiver():
                try:
                    async for event in conn:
                        if event.event == "transcript.partial":
                            logger.info("PARTIAL: %s",event.text)
                        elif event.event == "transcript.final":
                            transcript = event.text
                            logger.info("FINAL: %s",transcript)

                            if transcript and transcript.strip():
                                logger.info("GOING FOR LLM QUERY---")
                                asyncio.create_task(llm_query(transcript,external_media_port,external_media_ip))

                        elif event.event == "vad.speech_start":
                            logger.info("Speech started")

                        elif event.event == "vad.speech_end":
                            logger.info("Speech ended")

                        elif event.event == "error":
                            logger.error("SARVAM ERROR: %s | %s",event.code,event.message)

                            if event.is_fatal:
                                break

                        elif event.event == "session.end":
                            logger.info("Sarvam STT session ended")
                            break

                except asyncio.CancelledError:
                    raise

                except Exception:
                    logger.exception("Sarvam STT receiver error")

            recv_task = asyncio.create_task(receiver())
            try:
                while True:
                    audio = await queue.get()
                    if audio is None:
                        queue.task_done()
                        logger.info("STOPPING STT WORKER")
                        break

                    try:
                        await conn.send_realtime_audio_input(
                            RealtimeAudioInput(
                                audio=base64.b64encode(audio).decode("utf-8")
                            )
                        )
                    finally:
                        queue.task_done()

                # End the streaming session gracefully
                await conn.send_realtime_end(RealtimeEnd())
                #logger.info("ENDING STT REALTIME SESSION---")

                # Wait for the final events and session.end
                await recv_task

            except asyncio.CancelledError:
                raise

            except Exception:
                logger.exception("Sarvam STT worker failed for port %s",external_media_port)

            finally:
                if not recv_task.done():
                    recv_task.cancel()
                    try:
                        await recv_task
                    except asyncio.CancelledError:
                        pass

                logger.info("Sarvam STT worker stopped for port %s",external_media_port)
                
    elif STT_ENGINE=="openai":
        queue = stt_queues[external_media_port]
        
        async with client_stt.realtime.connect(model=STT_MODEL) as conn:
        
                await conn.session.update(
                    session={
                        "type": "realtime",
                        "audio": {
                            "input": {
                                "format": {
                                    "type": "audio/pcmu"
                                },
                                "transcription": {
                                    "model": "gpt-4o-mini-transcribe",
                                    "language": "gu"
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
                            logger.info("PARTIAL OPENAI: %s %s", event.delta,external_media_port)
                        elif event.type == "conversation.item.input_audio_transcription.completed":
                            logger.info("FINAL OPENAI: %s %s", event.transcript,external_media_port)
                            transcript = event.transcript
                            if isinstance(transcript, bytes):
                                transcript = transcript.decode("utf-8")
        
                            if transcript:
                                asyncio.create_task(llm_query(transcript, external_media_port,external_media_ip))
                            # else:
                            #     start_tts(TTS_VOICE, "kindly speak in detail so I can understand, can you please repeat, I can understand English, Hindi and Gujarati languages.", external_media_port,external_media_ip)
        
                        elif event.type == "error":
                            logger.error("ERROR EVENT: %s", event)
        
                recv_task = asyncio.create_task(receiver())
        
                try:
                    while True:
                        audio = await queue.get()
                        if audio is None:
                            logger.info("STOPPING STT WORKER")
                            break
        
                        await conn.input_audio_buffer.append(audio=base64.b64encode(audio).decode("ascii"))
                        #logger.info("APPENDING AUDIO")
                        queue.task_done()
                finally:
                    await conn.input_audio_buffer.commit()
                    #logger.info("COMMITING AUDIO")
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
            logger.info("STOPPING RTP WORKER")
            break

        streamer.send_ulaw(item)

        q.task_done()

def tts_worker(external_media_port,external_media_ip):
    q = tts_queues[external_media_port]

    while True:
        item = q.get()

        if item is None:
            logger.info("STOPPING TTS WORKER")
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
    #ensure_tts_worker(external_media_port,external_media_ip)

    buffer = ""
    call_id = user_details[external_media_port]["call_id"]
    thread_id = call_id
    caller_number = user_details[external_media_port]["caller_number"]
    user_id = "Prahi"
    contact_name = user_details[external_media_port]["contact_name"]
    phone = user_details[external_media_port]["caller_number"]
    ws_manager = user_details[external_media_port]["ws_manager"]
    handoff_to = "101"
    account_id = "asdafsdfs"

    async for event in agent_pass_booking.astream_events(
    {"messages": [HumanMessage(content=query)]},
    {
        "configurable": {"thread_id": thread_id,"call_id":call_id,"user_id": user_id,"user_name": contact_name,"phone": phone,"account_id": account_id,"caller_number":caller_number,"ws_manager":ws_manager,"handoff_to":handoff_to}
    },
    context=context_schema(user_name=contact_name),
    version="v2"
):

        if event["event"] == "on_chat_model_stream":
            chunk = event["data"]["chunk"]
            #logger.info("LLM RESPONSE: %s %s",chunk.content,external_media_port)

            if chunk.content:
                buffer += chunk.content

                if len(buffer) > 70 or buffer.endswith((".", "!", "?")):
                    logger.info("LLM RESPONSE: %s %s",buffer,external_media_port)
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
    logger.info("INSIDE STOP TTS FUNCTION: %s",external_media_port)

    if event:
        logger.info("SET EVENT FOR STOPPING TTS: %s",external_media_port)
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
    #ensure_rtp_worker(external_media_port, external_media_ip)
    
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

                for chunk in response.iter_content(chunk_size=320):

                    if stop_event.is_set():
                        logger.info("STOPPING SARVAM TTS: %s",external_media_port)
                        break

                    if not chunk:
                        continue

                    buffer.extend(chunk)

                    while len(buffer) >= 160:

                        if stop_event.is_set():
                            logger.info("STOPPING SARVAM TTS: %s",external_media_port)
                            break

                        ulaw_packet = bytes(buffer[:160])
                        del buffer[:160]

                        ulaw_queues[external_media_port].put(ulaw_packet)

                # Send the remaining audio, padded with μ-law silence.
                if buffer and not stop_event.is_set():
                    buffer.extend(b'\xff' * (160 - len(buffer)))
                    ulaw_queues[external_media_port].put(bytes(buffer))

        except requests.RequestException as e:
            logger.exception("SARVAM TTS ERROR | error: %s", e)
            if e.response is not None:
                logger.info("RESPONSE DETAILS | response: %s", e.response.text)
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
                        logger.info("STOPPING DEEPGRAM TTS")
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
            logger.exception("DEEPGRAM TTS ERROR | error: %s", e)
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
                    logger.info("STOPPING TTS")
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
    logger.info("CALL CONNECTED TO BOT")
    try:
        async for message in websocket:
            message = json.loads(message)
            event = message['event']
            if event=='stasis_start':
                #logger.info("STASIS START")
                external_media_port = int(message['stasis_start']['external_media_port'])
                external_media_ip = message['stasis_start']['external_media_ip']
                streamer = library.RTPStreamer(sock,external_media_ip,external_media_port)
                prompt_path = prompt_dir / "welcome_grains.ulaw"
                ensure_rtp_worker(external_media_port,external_media_ip)
                streamer.write_ulaw_audio(prompt_path,ulaw_queues[external_media_port])
                
                #streamer.stream_ulaw_audio(prompt_path)
                #start_tts(TTS_VOICE, "નમસ્કાર, અન્નપૂર્ણા ટ્રેડર્સમાં આપનું સ્વાગત છે. અમારી પાસે શરબતી ઘઉં, બાસમતી ચોખા, બાજરી અને રાગી ઉપલબ્ધ છે. કૃપા કરીને તમારી જરૂરિયાત જણાવો, હું તમને તરત જ ભાવ (ક્વોટેશન) આપી દઈશ.", external_media_port,external_media_ip)
            elif event=='start':
                call_id = message['start']['callSid']
                stream_id = message['start']['streamSid']
                caller_number = message['start']['from']
                did_number = message['start']['to']
                external_media_port = int(message['start']['external_media_port'])
                external_media_ip = message['start']['external_media_ip']
                ws_manager.register(call_id, websocket)
                if caller_number=="101":
                    contact_name = "Prahi"
                else:
                    contact_name = "Dear,"
                logger.info("CALL STARTED | call_id: %s | caller_number: %s | did_number: %s | contact_name: %s",call_id,caller_number,did_number,contact_name,)
                user_details[external_media_port] = {"call_id":call_id,"caller_number":caller_number,"did_number":did_number,"contact_name":contact_name,"ws_manager":ws_manager}
                
                #create queue for STT - write audio to the queue
                stt_queues[external_media_port] = asyncio.Queue()
                #create STT worker channel wise
                stt_tasks[external_media_port] = asyncio.create_task(stt_worker(external_media_port,external_media_ip))
                # Initialize TTS
                ensure_tts_worker(external_media_port, external_media_ip)

            elif event=='media':
                call_id = message['media']['callSid']
                payload = message['media']['payload']
                external_media_port = int(message['media']['external_media_port'])
                decoded_audio = base64.b64decode(payload)
                if external_media_port in stt_queues:
                    #write audio on the STT queue for the channel(call)
                    await stt_queues[external_media_port].put(decoded_audio)
                    #logger.info("MEDIA RECEIVED | call_id=%s | port=%s | bytes=%s | queue_size=%s",call_id,external_media_port,len(decoded_audio),stt_queues[external_media_port].qsize())
            elif event=='talk_start':
                call_id = message['talk_start']['callSid']
                external_media_port = int(message['talk_start']['external_media_port'])
                #interrupt handling (when caller starts speaking - stopping Bot reply)
                stop_tts(external_media_port)
                logger.info("STOP TTS FUNCTION CALLED: %s",external_media_port)
            elif event=='talk_end':
                call_id = message['talk_end']['callSid']
                external_media_port = int(message['talk_end']['external_media_port'])
                #logger.info("TALK END RECEIVED FROM TELEPHONY: %s",external_media_port)
            elif event=='stop':
                call_id = message['stop']['callSid']
                external_media_port = int(message['stop']['external_media_port'])
                #await websocket.close()
                logger.info("CALL STOPPED | call_id: %s", call_id)
                
                #putting signal of exit/stop worker
                if external_media_port in stt_queues:
                    await stt_queues[external_media_port].put(None)
                if external_media_port in ulaw_queues:
                    ulaw_queues[external_media_port].put(None)

                if external_media_port in tts_queues:
                    tts_queues[external_media_port].put(None)
                    
                # #removing queue element from dict
                # stt_queues.pop(external_media_port, None)
                # tts_queues.pop(external_media_port, None)
                # ulaw_queues.pop(external_media_port, None)
                
                # #removing worker element from dict
                # stt_tasks.pop(external_media_port, None)
                # tts_workers.pop(external_media_port, None)
                # rtp_workers.pop(external_media_port, None)

                # logger.info("STT QUEUES RUNNING: %s", len(stt_queues))
                # logger.info("TTS QUEUES RUNNING: %s", len(tts_queues))
                # logger.info("RTP QUEUES RUNNING: %s", len(ulaw_queues))
                # logger.info("STT WORKERS RUNNING: %s", len(stt_tasks))
                # logger.info("TTS WORKERS RUNNING: %s", len(tts_workers))
                # logger.info("RTP WORKERS RUNNING: %s", len(rtp_workers))
    except websockets.exceptions.ConnectionClosed:
        pass
    except Exception as e:
        logger.exception("UNHANDLED SERVER ERROR | error: %s", e)
    finally:
        logger.info("CALL DISCONNECTED")
        if call_id:
            ws_manager.unregister(call_id)
        #await websocket.close()

async def main():
    async with websockets.serve(handle_voice_stream, HOST, PORT):
        logger.info("BOT SERVER RUNNING ON | url: ws://%s:%s", HOST, PORT)
        await asyncio.Future()  # run forever

if __name__ == "__main__":
    asyncio.run(main())