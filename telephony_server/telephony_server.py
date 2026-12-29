from dotenv import load_dotenv
load_dotenv()
import websockets
import asyncio
import socket
import json
import requests
import time
import os
import uuid
import base64
import random
#import config as cf
import redis
from ari_class import ARIClass
from cachetools import TTLCache
import config as cfg
import numpy as np
from silero_vad import load_silero_vad, VADIterator
import torch
torch.set_num_threads(1)
import audioop
import logging
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(name)s - %(message)s"
)
logger = logging.getLogger(__name__)

ari = ARIClass()

cache = TTLCache(maxsize=100, ttl=300)
ws_bot_url = cfg.BOT_URL #'ws://127.0.0.1:8080'
ws_bot_client = None

current_dir = os.getcwd()
prompt_path = os.path.join(current_dir, "..", "prompts/")
channel_playbacks = {}
external_media_channels = {}
bridges = {}

# Per-call VAD resources
vad_audio_queues = {}
vad_audio_tasks = {}
call_vad_states = {}

# Existing media forwarding queues
rtp_audio_queues = {}
rtp_audio_tasks = {}

# Protect concurrent WebSocket sends
ws_send_lock = asyncio.Lock()

# Load ONNX model once globally (thread-safe for creating separate VADIterators)
vad_model = load_silero_vad(onnx=True)
CHUNK_SAMPLES = 256  # Required by Silero VAD for 8000 Hz (32ms)
# Store per-call VAD state keyed by "port:<port>"
call_vad_states: dict[str, dict] = {}

# How call_vad_states looks in memory during two concurrent calls:
# {
#     "port:15605": {
#         "iterator": <VADIterator object for caller 1>,
#         "buffer": array([0.012, -0.004, ...], dtype=float32),
#         "is_speaking": True,
#         "last_seen": 1734439800.12
#     },
#     "port:15606": {
#         "iterator": <VADIterator object for caller 2>,
#         "buffer": array([0.000, 0.001, ...], dtype=float32),
#         "is_speaking": False,
#         "last_seen": 1734439800.14
#     }
# }

def ensure_call_workers(key):

    # Create VAD queue and worker
    if key not in vad_audio_queues:

        vad_audio_queues[key] = asyncio.Queue(maxsize=200)

        vad_audio_tasks[key] = asyncio.create_task(
            vad_worker(key)
        )

        logger.info("VAD QUEUE CREATED | %s", key)

    # Create media queue and worker
    if key not in rtp_audio_queues:

        rtp_audio_queues[key] = asyncio.Queue(maxsize=100)

        rtp_audio_tasks[key] = asyncio.create_task(
            rtp_audio_worker(key)
        )

        logger.info("RTP MEDIA QUEUE CREATED | %s", key)

async def rtp_audio_worker(key):
    q = rtp_audio_queues[key]
    while True:
        payload = await q.get()
        try:
            if payload is None:
                break

            await process_stream_data(key, payload)

        except Exception:
            logger.exception(
                "RTP AUDIO PROCESSING ERROR | %s", key
            )

        finally:
            q.task_done()

def get_or_create_vad_state(key: str) -> dict:
    if key not in call_vad_states:
        call_vad_states[key] = {
            "iterator": VADIterator(
                vad_model,
                threshold=0.8,              # Tune 0.6 - 0.8 to reject background noise
                sampling_rate=8000,
                min_silence_duration_ms=700, # Matches your 700ms pause
                speech_pad_ms=100,
            ),
            "buffer": np.array([], dtype=np.float32),
            "is_speaking": False,
            "last_seen": time.monotonic(),
        }
    state = call_vad_states[key]
    state["last_seen"] = time.monotonic()
    return state

def cleanup_stale_calls(max_idle_sec: float = 30.0):
    """Call this periodically or on call hangup to prevent memory leaks."""
    now = time.monotonic()
    stale_keys = [k for k, v in call_vad_states.items() if now - v["last_seen"] > max_idle_sec]
    for k in stale_keys:
        del call_vad_states[k]

async def cleanup_call_workers(key):

    logger.info("CLEANING UP CALL WORKERS | %s", key)

    # Stop VAD worker
    if key in vad_audio_queues:

        q = vad_audio_queues[key]

        await q.put(None)

        task = vad_audio_tasks.pop(key, None)

        if task:
            await task

        vad_audio_queues.pop(key, None)

    # Stop RTP media worker
    if key in rtp_audio_queues:

        q = rtp_audio_queues[key]

        await q.put(None)

        task = rtp_audio_tasks.pop(key, None)

        if task:
            await task

        rtp_audio_queues.pop(key, None)

    # Remove VAD state
    call_vad_states.pop(key, None)

    # Remove cached call information
    cache.pop(key, None)

    logger.info("CALL CLEANUP COMPLETED | %s", key)

async def vad_worker(key):

    q = vad_audio_queues[key]

    state = get_or_create_vad_state(key)

    logger.info("VAD WORKER STARTED | %s", key)

    while True:

        rtp_payload = await q.get()

        try:

            if rtp_payload is None:
                break

            state["last_seen"] = time.monotonic()

            # ---------------------------------
            # 1. Decode G.711 μ-law to PCM16
            # ---------------------------------

            pcm_bytes = audioop.ulaw2lin(rtp_payload, 2)

            # PCM16 -> Float32 [-1.0, 1.0]

            samples = (
                np.frombuffer(pcm_bytes, dtype=np.int16)
                .astype(np.float32) / 32768.0
            )

            # ---------------------------------
            # 2. Append samples to VAD buffer
            # ---------------------------------

            state["buffer"] = np.concatenate(
                (state["buffer"], samples)
            )

            # ---------------------------------
            # 3. Process exact 256-sample chunks
            # ---------------------------------

            while len(state["buffer"]) >= CHUNK_SAMPLES:

                chunk = state["buffer"][:CHUNK_SAMPLES]

                state["buffer"] = state["buffer"][CHUNK_SAMPLES:]

                # Silero expects a torch Tensor
                audio_tensor = torch.from_numpy(
                    chunk.copy()
                )

                speech_event = state["iterator"](
                    audio_tensor,
                    return_seconds=False
                )

                # ---------------------------------
                # 4. Speech START detection
                # ---------------------------------

                if speech_event and "start" in speech_event:

                    state["is_speaking"] = True

                    logger.info(
                        "HUMAN SPEECH STARTED | %s",
                        key
                    )

                    external_media_port = key.split(":")[1]

                    talk_start_event = {
                        "event": "talk_start",
                        "talk_start": {
                            "accountSid": "1234",
                            "streamSid": "",
                            "callSid": "",
                            "from": "",
                            "to": "",
                            "external_media_port": external_media_port
                        },
                        "streamSid": ""
                    }

                    await send_bot_event(talk_start_event)

                # ---------------------------------
                # 5. Speech END detection
                # ---------------------------------

                elif speech_event and "end" in speech_event:
                    await time.sleep(0.5)

                    state["is_speaking"] = False

                    logger.info(
                        "HUMAN SPEECH ENDED | %s",
                        key
                    )

                    external_media_port = key.split(":")[1]

                    talk_end_event = {
                        "event": "talk_end",
                        "talk_end": {
                            "accountSid": "1234",
                            "streamSid": "",
                            "callSid": "",
                            "from": "",
                            "to": "",
                            "external_media_port": external_media_port
                        },
                        "streamSid": ""
                    }

                    await send_bot_event(talk_end_event)

            # ---------------------------------
            # 6. Forward audio only during speech
            # ---------------------------------

            if state["is_speaking"]:

                media_queue = rtp_audio_queues[key]

                if not media_queue.full():

                    media_queue.put_nowait(rtp_payload)

                else:

                    logger.warning(
                        "MEDIA QUEUE FULL | %s",
                        key
                    )

        except Exception:

            logger.exception(
                "VAD WORKER ERROR | %s",
                key
            )

        finally:

            q.task_done()

    logger.info("VAD WORKER STOPPED | %s", key)
        
async def send_bot_event(event):
    global ws_bot_client
    async with ws_send_lock:
        if ws_bot_client is None:
            await connect_bot_websocket()

        try:
            await ws_bot_client.send(json.dumps(event))

        except websockets.exceptions.ConnectionClosed:
            logger.warning("BOT WEBSOCKET CLOSED | RECONNECTING")
            await connect_bot_websocket()
            await ws_bot_client.send(json.dumps(event))

async def connect_bot_websocket():
    global ws_bot_client
    try:
        ws_bot_client = await websockets.connect(ws_bot_url)
        logger.info("BOT SERVER CONNECTED")
    except Exception as e:
        logger.exception("WEBSOCKET CONNECTION ERROR | error: %s", e)
        
async def listen_to_bot_message(websocket):
    try:
        while True:
            message = await websocket.recv()
            message = json.loads(message)
            event = message['event']
            
            if event=='handoff':
                call_id = message['handoff']['callSid']
                handoff_to = message['handoff']['handoff_to']
                logger.info("HANDOFF EVENT RECEIVED FOR CALLID %s", call_id)
                ari.set_channel_variable(call_id,"handoff_to",handoff_to)
                ari.continue_in_dialplan(call_id)
    except websockets.exceptions.ConnectionClosed:
        print("Connection closed")

# UDP RTP Server handler
# async def udp_server(host=cfg.RTP_SERVER, port=cfg.RTP_PORT):
#     loop = asyncio.get_running_loop()
#     udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
#     udp.bind((host, port))
#     udp.setblocking(False)

#     logger.info("RTP MEDIA SERVER LISTENING ON | HOST:PORT %s:%s", host, port)

#     while True:
#         msg, rinfo = await loop.sock_recvfrom(udp, 2048)

#         # Extract RTP payload (skip first 12 bytes)
#         rtp_payload = msg[12:]

#         # Create Redis key e.g port:15605
#         key = "port:"+str(rinfo[1])
        
#         if key not in rtp_audio_queues:
#             rtp_audio_queues[key] = asyncio.Queue(maxsize=100)
#             rtp_audio_tasks[key] = asyncio.create_task(rtp_audio_worker(key))
        
#         state = get_or_create_vad_state(key)
#         # 1. Decode 8000 Hz ulaw -> float32 [-1.0, 1.0]
#         pcm_bytes = audioop.ulaw2lin(rtp_payload, 2)
#         samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
#         state["buffer"] = np.concatenate((state["buffer"], samples))
        
#         # 2. Feed exact 256-sample chunks into this call's VADIterator
#         while len(state["buffer"]) >= CHUNK_SAMPLES:
#             chunk = state["buffer"][:CHUNK_SAMPLES]
#             state["buffer"] = state["buffer"][CHUNK_SAMPLES:]

#             speech_event = state["iterator"](chunk, return_seconds=False)
#             if speech_event:
#                 if "start" in speech_event:
#                     state["is_speaking"] = True
#                     logger.info("[%s] Human speech STARTED", key)
#                     if ws_bot_client is None:
#                         await connect_bot_websocket()
#                     external_media_port = rinfo[1]
#                     talk_start_event = {'event':'talk_start','talk_start':{'accountSid':'1234','streamSid':'','callSid':'','from':'','to':'','external_media_port':external_media_port},'streamSid':''}
#                     try:
#                         await ws_bot_client.send(json.dumps(talk_start_event))
#                     except websockets.exceptions.ConnectionClosed:
#                         await connect_bot_websocket()
#                         await ws_bot_client.send(json.dumps(talk_start_event))

#                 elif "end" in speech_event:
#                     state["is_speaking"] = False
#                     logger.info("[%s] Human speech ENDED", key)
#                     if ws_bot_client is None:
#                         await connect_bot_websocket()
#                     external_media_port = rinfo[1]
#                     talk_end_event = {'event':'talk_end','talk_end':{'accountSid':'1234','streamSid':'','callSid':'','from':'','to':'','external_media_port':external_media_port},'streamSid':''}
#                     try:
#                         await ws_bot_client.send(json.dumps(talk_end_event))
#                     except websockets.exceptions.ConnectionClosed:
#                         await connect_bot_websocket()
#                         await ws_bot_client.send(json.dumps(talk_end_event))
        
#         if state["is_speaking"]:
#             logger.info("SENDING RTP PAYLOAD: %s",key)
#             #asyncio.create_task(process_stream_data(key,rtp_payload))
#             q = rtp_audio_queues[key]
#             if not q.full():
#                 q.put_nowait(rtp_payload)
#             else:
#                 logger.warning("RTP QUEUE FULL | %s | size=%s",key,q.qsize())

async def udp_server(host=cfg.RTP_SERVER, port=cfg.RTP_PORT):

    loop = asyncio.get_running_loop()

    udp = socket.socket(
        socket.AF_INET,
        socket.SOCK_DGRAM
    )

    udp.bind((host, port))
    udp.setblocking(False)

    logger.info(
        "RTP MEDIA SERVER LISTENING | %s:%s",
        host,
        port
    )

    while True:

        msg, rinfo = await loop.sock_recvfrom(
            udp,
            2048
        )

        try:

            # Skip RTP header (12 bytes)
            rtp_payload = msg[12:]

            if not rtp_payload:
                continue

            # Identify call
            key = "port:" + str(rinfo[1])

            # Create per-call workers
            ensure_call_workers(key)

            # Push raw μ-law RTP payload to VAD queue
            q = vad_audio_queues[key]

            if not q.full():

                q.put_nowait(rtp_payload)

            else:

                logger.warning(
                    "VAD QUEUE FULL | %s | size=%s",
                    key,
                    q.qsize()
                )

        except Exception:

            logger.exception(
                "UDP RTP RECEIVING ERROR"
            )

async def process_stream_data(key,rtp_payload):
    try:
        if cache.get(key):
            #logger.info("DATA GOT FROM CACHE....")
            parsed_call_data = cache.get(key)
            call_id = parsed_call_data['call_id']
            caller_number = parsed_call_data['caller_number']
            did_number = parsed_call_data['did_number']
            external_media_port = parsed_call_data['external_media_port']
            base64_bytes = base64.b64encode(rtp_payload)
            base64_string = base64_bytes.decode('utf-8')
            start_event = {'event':'start','sequenceNumber':1,'start':{'accountSid':'1234','streamSid':'','callSid':call_id,'from':caller_number,'to':did_number,'external_media_port':external_media_port,'mediaFormat':{'encoding':'audio/x-mulaw','sampleRate': 8000,'bitRate': 64, 'bitDepth':8}},'streamSid':''}
            media_event = {'event': 'media','sequenceNumber': 2,'media': {'chunk': 1,'timestamp': 208,'callSid':call_id,'payload': base64_string,'external_media_port':external_media_port,'external_media_ip':cfg.ASTERISK_SERVER_IP},'streamSid': 'vkslvs'}
            stop_event = {'event':'stop','sequenceNumber': 2,'stop':{'callSid':call_id,'reason':'call_disconnected'},'streamSid':''}
            # if ws_bot_client:
            #     await ws_bot_client.send(json.dumps(media_event))
            #     #await ws.close(code=1000, reason="Client done")
            if ws_bot_client is None:
                await connect_bot_websocket()
            try:
                await ws_bot_client.send(json.dumps(media_event))
            except websockets.exceptions.ConnectionClosed:
                logger.info("RECONNECTING AFTER CLOSE")
                await connect_bot_websocket()
                await ws_bot_client.send(json.dumps(media_event))
        else:
            # get data from redis and set in cache to retrieve frequently later
            r = redis.Redis(host=cfg.REDIS_HOST, port=cfg.REDIS_PORT, db=0)
            call_data = r.hgetall(key)
            parsed_call_data = {k.decode('utf-8'): v.decode('utf-8') for k, v in call_data.items()}
            cache[key] = parsed_call_data
            call_id = parsed_call_data['call_id']
            caller_number = parsed_call_data['caller_number']
            did_number = parsed_call_data['did_number']
            external_media_port = parsed_call_data['external_media_port']
            base64_bytes = base64.b64encode(rtp_payload)
            base64_string = base64_bytes.decode('utf-8')
            start_event = {'event':'start','sequenceNumber':1,'start':{'accountSid':'1234','streamSid':'','callSid':call_id,'from':caller_number,'to':did_number,'external_media_port':external_media_port,'external_media_ip':cfg.ASTERISK_SERVER_IP,'mediaFormat':{'encoding':'audio/x-mulaw','sampleRate': 8000,'bitRate': 64, 'bitDepth':8}},'streamSid':''}
            media_event = {'event': 'media','sequenceNumber': 2,'media': {'chunk': 1,'timestamp': 208,'payload': base64_bytes,'external_media_port':external_media_port},'streamSid': 'vkslvs'}
            stop_event = {'event':'stop','sequenceNumber': 2,'stop':{'callSid':call_id,'reason':'call_disconnected'},'streamSid':''}

            # connecting to Bot websocket server on call start
            await connect_bot_websocket()
            bot_listener_task = asyncio.create_task(listen_to_bot_message(ws_bot_client))

            if ws_bot_client:
                await ws_bot_client.send(json.dumps(start_event))
                #await ws.close(code=1000, reason="Client done")

    except Exception as e:
        logger.exception("ERROR IN PROCESS STREAM DATA | error: %s", e)

async def ari_events(user,password,app):
    # Websocket connection to ARI App
    url = "ws://"+cfg.ASTERISK_SERVER+":"+cfg.ASTERISK_PORT+"/ari/events?api_key="+user+":"+password+"&app="+app
    async with websockets.connect(url) as ws:
        unique_id = str(uuid.uuid4())
        while True:
            msg = await ws.recv()
            msg = json.loads(msg)
            event_type = msg['type']
            
            if(event_type=='StasisStart'):
                channelid = msg['channel']['id']
                channel_name = msg['channel']['name']
                channel_name = channel_name.split("/")[0]
                
                ari.answer_call(channelid)
                
                # Tracking SIP channel
                if channel_name=='PJSIP':
                    caller_number = msg['channel']['caller']['number']
                    did_number = msg['channel']['dialplan']['exten']
                    
                    incoming_sip_channel_id = channelid
                    #ari.play_prompt(incoming_sip_channel_id,prompt_path+'welcome_new')
                    #response = ari.create_external_media(cfg.APP,cfg.RTP_SERVER+":"+str(cfg.RTP_PORT),cfg.CODEC)
                    response = ari.create_external_media(cfg.APP,cfg.EXTERNAL_APP_SERVER+":"+str(cfg.RTP_PORT),cfg.CODEC)
                    external_media_channelid = response['id']
                    port = response['channelvars']['UNICASTRTP_LOCAL_PORT']
                    logger.info("EXTERNAL MEDIA CHANNEL CREATED | channel_id: %s | port: %s",external_media_channelid,port,)
                    #external_media_channels[incoming_sip_channel_id] = external_media_channelid
                    external_media_channels[incoming_sip_channel_id] = {"channel_id": external_media_channelid,"port": port}

                    # Setting callid and port mapping
                    r = redis.Redis(host=cfg.REDIS_HOST, port=cfg.REDIS_PORT, db=0)
                    call_data = {"call_id": incoming_sip_channel_id,"caller_number": caller_number,"did_number": did_number,"external_media_port":port}
                    r.hset("port:"+str(port), mapping=call_data)
                    
                    # create bridge and add SIP,ExternalMedia channels into the bridge
                    bridge_id = ari.create_bridge(unique_id,"mixing")
                    bridges[incoming_sip_channel_id] = bridge_id
                    ari.add_channel_in_bridge(bridge_id,incoming_sip_channel_id)
                    ari.add_channel_in_bridge(bridge_id,external_media_channelid)
                    
                    # set here your welcome prompt
                    #ari.play_prompt(incoming_sip_channel_id,prompt_path+'welcome_grains')
                    #ari.play_prompt_on_bridge(bridge_id,prompt_path+'welcome_grains')
                    
                    #streaming welcome message - sending stasis_start event to Bot - Bot can stream welcome message
                    stasis_start_event = {'event':'stasis_start','sequenceNumber':1,'stasis_start':{'accountSid':'1234','streamSid':'','callSid':'','from':caller_number,'to':did_number,'external_media_port':port,'external_media_ip':cfg.ASTERISK_SERVER_IP,'mediaFormat':{'encoding':'audio/x-mulaw','sampleRate': 8000,'bitRate': 64, 'bitDepth':8}},'streamSid':''}
                    if ws_bot_client is None:
                        await connect_bot_websocket()
                    try:
                        #logger.info("SENDING STASIS START EVENT TO BOT")
                        await ws_bot_client.send(json.dumps(stasis_start_event))
                        #logger.info("SENT STASIS START EVENT TO BOT")
                    except websockets.exceptions.ConnectionClosed:
                        logger.info("RECONNECTING AFTER CLOSE")
                        await connect_bot_websocket()
                        await ws_bot_client.send(json.dumps(stasis_start_event))
                
            elif(event_type=='StasisEnd'):
                call_id = msg['channel']['id']
                channel_name = msg['channel']['name']
                channel_name = channel_name.split("/")[0]
                
                if call_id in bridges:
                    bridge_id = bridges.get(call_id)
                    del bridges[call_id]
                    ari.delete_bridge(bridge_id)
                if call_id in external_media_channels:
                    logger.info("END: %s",external_media_channelid)
                    media_info = external_media_channels.get(call_id)
                    external_media_channelid = media_info["channel_id"]
                    external_media_port = "port:"+str(media_info["port"])
                    del external_media_channels[call_id]
                    ari.hangup_call(str(external_media_channelid))
                # if call_id in external_media_channels:
                # 	del external_media_channels[call_id]

                if channel_name=='PJSIP':
                    stop_event = {'event':'stop','sequenceNumber': 2,'stop':{'callSid':call_id,'reason':'call_disconnected','external_media_port':str(media_info["port"]),'external_media_ip':cfg.ASTERISK_SERVER_IP},'streamSid':''}
                    if ws_bot_client is None:
                        await connect_bot_websocket()
                    try:
                        await ws_bot_client.send(json.dumps(stop_event))
                    except websockets.exceptions.ConnectionClosed:
                        logger.info("RECONNECTING AFTER CLOSE IN STOP EVENT")
                        await connect_bot_websocket()
                        await ws_bot_client.send(json.dumps(stop_event))
                    #cleanup_stale_calls()
                    await cleanup_call_workers(external_media_port)
                    call_vad_states.pop(external_media_port, None)
                    logger.info("DELETED VAD STATES FOR: %s",external_media_port)
                    if os.path.exists("/tmp/"+call_id+".raw"):
                        os.remove("/tmp/"+call_id+".raw")
                    if os.path.exists("/tmp/"+call_id+"_tts.pcm"):
                        os.remove("/tmp/"+call_id+"_tts.pcm")
                    if os.path.exists("/tmp/"+call_id+"_tts_new.raw"):
                        os.remove("/tmp/"+call_id+"_tts_new.raw")


async def main():
    #bot_listener_task = asyncio.create_task(listen_to_bot_message(ws_bot_client))
    udp_task = asyncio.create_task(udp_server())
    ari_task = asyncio.create_task(ari_events(user=cfg.ARI_USER, password=cfg.ARI_PASS, app=cfg.APP))
    await asyncio.gather(udp_task, ari_task)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("SERVER STOPPED")