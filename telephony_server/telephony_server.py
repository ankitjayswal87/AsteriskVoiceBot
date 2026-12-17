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

async def connect_bot_websocket():
    global ws_bot_client
    try:
        ws_bot_client = await websockets.connect(ws_bot_url)
        logger.info("BOT SERVER CONNECTED")
    except Exception as e:
        logger.exception("WEBSOCKET CONNECTION ERROR | error: %s", e)

# UDP RTP Server handler
async def udp_server(host=cfg.RTP_SERVER, port=cfg.RTP_PORT):
    loop = asyncio.get_running_loop()
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind((host, port))
    udp.setblocking(False)

    logger.info("RTP MEDIA SERVER LISTENING ON | HOST:PORT %s:%s", host, port)

    while True:
        msg, rinfo = await loop.sock_recvfrom(udp, 2048)

        # Extract RTP payload (skip first 12 bytes)
        rtp_payload = msg[12:]

        # Create Redis key e.g port:15605
        key = "port:"+str(rinfo[1])
        state = get_or_create_vad_state(key)
        # 1. Decode 8000 Hz ulaw -> float32 [-1.0, 1.0]
        pcm_bytes = audioop.ulaw2lin(rtp_payload, 2)
        samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        state["buffer"] = np.concatenate((state["buffer"], samples))
        
        # 2. Feed exact 256-sample chunks into this call's VADIterator
        while len(state["buffer"]) >= CHUNK_SAMPLES:
            chunk = state["buffer"][:CHUNK_SAMPLES]
            state["buffer"] = state["buffer"][CHUNK_SAMPLES:]

            speech_event = state["iterator"](chunk, return_seconds=False)
            if speech_event:
                if "start" in speech_event:
                    state["is_speaking"] = True
                    logger.info("[%s] Human speech STARTED", key)
                    # Trigger barge-in / clear outgoing audio queue here
                    # asyncio.create_task(on_speech_start(key))

                elif "end" in speech_event:
                    state["is_speaking"] = False
                    logger.info("[%s] Human speech ENDED", key)
                    # Trigger end-of-utterance processing here
                    # asyncio.create_task(on_speech_end(key))
        
        asyncio.create_task(process_stream_data(key,rtp_payload))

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
            #bot_listener_task = asyncio.create_task(listen_to_bot_message(ws_bot_client))

            if ws_bot_client:
                await ws_bot_client.send(json.dumps(start_event))
                #await ws.close(code=1000, reason="Client done")

    except Exception as e:
        logger.exception("ERROR IN PROCESS STREAM DATA | error: %s", e)

async def ari_events(user,password,app):
    # Websocket connection to ARI App
    #url = "ws://localhost:8088/ari/events?api_key=asterisk:asterisk&app=hello-world"
    #url = "ws://localhost:8088/ari/events?api_key="+user+":"+password+"&app="+app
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
                    r = redis.Redis(host='localhost', port=6379, db=0)
                    call_data = {"call_id": incoming_sip_channel_id,"caller_number": caller_number,"did_number": did_number,"external_media_port":port}
                    r.hset("port:"+str(port), mapping=call_data)
                    
                    # create bridge and add SIP,ExternalMedia channels into the bridge
                    bridge_id = ari.create_bridge(unique_id,"mixing")
                    bridges[incoming_sip_channel_id] = bridge_id
                    ari.add_channel_in_bridge(bridge_id,incoming_sip_channel_id)
                    ari.add_channel_in_bridge(bridge_id,external_media_channelid)
                    # set here your welcome prompt
                    ari.play_prompt(incoming_sip_channel_id,prompt_path+'welcome_grains')
            
            elif(event_type=='ChannelDtmfReceived'):
                channelid = msg['channel']['id']
                digit = msg['digit']
                if(digit=='1'):
                    ari.continue_in_dialplan(channelid)
                else:
                    ari.play_dtmf(channelid,digit)

            elif(event_type=='PlaybackStarted'):
                playback_id = msg['playback']['id']
                playback_channel_id = msg['playback']['target_uri'].split(':')[-1]
                # store playbackid in dictionary
                channel_playbacks[playback_channel_id] = playback_id

            elif(event_type=='ChannelTalkingStarted'):
                playback_channel_id = msg['channel']['id']
                
                if playback_channel_id in channel_playbacks:
                    playback_id = channel_playbacks.get(playback_channel_id)
                    del channel_playbacks[playback_channel_id]
                    # interrupt handling
                    ari.stop_prompt(playback_id)
                    
                if ws_bot_client is None:
                    await connect_bot_websocket()
                media_info = external_media_channels.get(playback_channel_id)
                external_media_port = media_info["port"]
                talk_start_event = {'event':'talk_start','talk_start':{'accountSid':'1234','streamSid':'','callSid':playback_channel_id,'from':'','to':'','external_media_port':external_media_port},'streamSid':''}
                try:
                    await ws_bot_client.send(json.dumps(talk_start_event))
                except websockets.exceptions.ConnectionClosed:
                    await connect_bot_websocket()
                    await ws_bot_client.send(json.dumps(talk_start_event))

                #ari.add_channel_in_bridge(bridge_id,incoming_sip_channel_id)
            elif(event_type=='ChannelTalkingFinished'):
                talk_end_channel_id = msg['channel']['id']
                #ari.remove_channel_from_bridge(bridge_id,incoming_sip_channel_id)
                #ari.play_music_on_hold(incoming_sip_channel_id,"default")
                media_info = external_media_channels.get(talk_end_channel_id)
                external_media_port = media_info["port"]
                talk_end_event = {'event':'talk_end','talk_end':{'accountSid':'1234','streamSid':'','callSid':talk_end_channel_id,'from':'','to':'','external_media_port':external_media_port},'streamSid':''}
                await ws_bot_client.send(json.dumps(talk_end_event))
                #random_filler_prompt = random.choice(filler_prompts)
                #time.sleep(2)
                # play random filler prompt here
                #ari.play_prompt(talk_end_channel_id,prompt_path+random_filler_prompt)
                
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
                    stop_event = {'event':'stop','sequenceNumber': 2,'stop':{'callSid':call_id,'reason':'call_disconnected','external_media_ip':cfg.ASTERISK_SERVER_IP},'streamSid':''}
                    #await ws_bot_client.send(json.dumps(stop_event))
                    if ws_bot_client is None:
                        await connect_bot_websocket()
                    try:
                        await ws_bot_client.send(json.dumps(stop_event))
                    except websockets.exceptions.ConnectionClosed:
                        logger.info("RECONNECTING AFTER CLOSE IN STOP EVENT")
                        await connect_bot_websocket()
                        await ws_bot_client.send(json.dumps(stop_event))
                    #cleanup_stale_calls()
                    call_vad_states.pop(external_media_port, None)
                    logger.info("DELETED VAD STATES FOR: %s",external_media_port)
                    if os.path.exists("/tmp/"+call_id+".raw"):
                        os.remove("/tmp/"+call_id+".raw")
                    if os.path.exists("/tmp/"+call_id+"_tts.pcm"):
                        os.remove("/tmp/"+call_id+"_tts.pcm")
                    if os.path.exists("/tmp/"+call_id+"_tts_new.raw"):
                        os.remove("/tmp/"+call_id+"_tts_new.raw")


#asyncio.get_event_loop().run_until_complete(ari_events(cf.USER,cf.PASS,cf.APP))
async def main():
    #await connect_bot_websocket()
    
    #bot_listener_task = asyncio.create_task(listen_to_bot_message(ws_bot_client))
    udp_task = asyncio.create_task(udp_server())
    ari_task = asyncio.create_task(ari_events(user=cfg.ARI_USER, password=cfg.ARI_PASS, app=cfg.APP))
    await asyncio.gather(udp_task, ari_task)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("SERVER STOPPED")