#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import sys, time, threading, math, json, os, argparse, shutil, re
from raspyrfm import *
import sensors
from datetime import datetime
import apiserver
import climatools
import rfmparam
import socketserver
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import urlparse
import json
from urllib.parse import urlparse, parse_qs
import sqlite3

lock = threading.Lock()
dblock = threading.Lock()
event = threading.Event()
event.set()
rfmlock = threading.Lock()
reloadConf = True
config = {}
cache = {}

script_dir = os.path.dirname(os.path.realpath(__file__))
if not os.path.exists(script_dir + "/868gw.conf"):
	if os.path.exists(script_dir + "/lacrossegw.conf"):
		shutil.move(script_dir + "/lacrossegw.conf", script_dir + "/868gw.conf")
	else:
		shutil.copyfile(script_dir + "/868gw.conf.tmpl", script_dir + "/868gw.conf")
with open(script_dir + "/868gw.conf") as jfile:
    config = json.load(jfile)
    jfile.close()

parser = argparse.ArgumentParser()
parser.add_argument("-m", "--module", type=int, metavar="1-4", help=u"RaspyRFM module 1-4", default=0)
args = parser.parse_args()

if args.module > 0:
	rfm = RaspyRFM(args.module, RFM69)
else:
	rfm = RaspyRFM(2, RFM69) # first try module #2
	if rfm == None:
		rfm = RaspyRFM(1, RFM69) # then try module #1

if rfm == None:
	print("No RFM69 module found!")
	exit()

influxClient = None
try:
    if "influxdb" in config:
        from influxdb import InfluxDBClient
        host = config["influxdb"]["host"]
        if host == "":
            raise Exception("No host given")
        influxClient = InfluxDBClient(
            host=host,
            port=config["influxdb"]["port"],
            username=config["influxdb"]["user"],
            password=config["influxdb"]["pass"]
        )
        influxClient.switch_database(config["influxdb"]["database"])
        print("InfluxDB1 client loaded")

except Exception as ex:
    print("InfluxDB1 Exception:", ex)

influxClient2 = None
try:
    import influxdb_client
    from influxdb_client import InfluxDBClient, Point, WritePrecision
    from influxdb_client.client.write_api import SYNCHRONOUS
    if config["influxdb2"]["url"] != "":
        influxClient2 = influxdb_client.InfluxDBClient(url=config["influxdb2"]["url"], token=config["influxdb2"]["token"], org=config["influxdb2"]["org"])
        influxapi = influxClient2.write_api(write_options=SYNCHRONOUS)
        print("InfluxDB2 client loaded")
except Exception as ex:
    print("InfluxDB2 Exception:", ex)

sql = None
def sql_purge():
    cur = sql.cursor()
    while True:
        time.sleep(300)
        dblock.acquire()
        print("Cleaning up SQL DB")
        cur.execute("""
            DELETE FROM sensors WHERE ts < (datetime('now', '-6 hours', 'localtime'))
        """)
        sql.commit()
        dblock.release()
try:
    sql = sqlite3.connect(":memory:", check_same_thread = False)
    cursor = sql.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sensors (
            id VAR_CHAR(12),
            ts datetime DEFAULT (datetime('now', 'localtime')),
            t float,
            rh float,
            ah float
        )
    """)
    sql.commit()
    threading.Thread(target=sql_purge, daemon=True).start()

except:
    pass

def on_connect(client, userdata, flags, rc, props):
        print("Connected MQTT with result code "+str(rc))

def on_disconnect(client, userdata, flags, rc, props):
        print("MQTT disconnected")

try:
    import paho.mqtt.client as mqtt
    mqttClient = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    mqttClient.loop_start()
    mqttClient.on_connect = on_connect
    mqttClient.on_disconnect = on_disconnect
    mqttClient.username_pw_set(
        config["mqtt"]["user"] if ("mqtt" in config) and ("user" in config["mqtt"]) else "",
        config["mqtt"]["pass"] if ("mqtt" in config) and ("pass" in config["mqtt"]) else None,
    )
    mqttClient.connect(
        config["mqtt"]["server"] if ("mqtt" in config) and ("server" in config["mqtt"]) else "127.0.0.1",
        config["mqtt"]["port"] if ("mqtt" in config) and ("port" in config["mqtt"]) else 1883,
        30
    )
except Exception as ex:
    mqttClient = None
    print("MQTT init error:", ex)

rfm.set_params(
    Freq = 868.300, # MHz center frequency
    Datarate = 9.579, # kbit/s baudrate
    ModulationType = rfm69.FSK, # modulation
    SyncPattern = [0x2d, 0xd4], # syncword
    Bandwidth = 240, # kHz
    AfcBandwidth = 200, # kHz
    #AfcFei = 0x0C, # AFC auto clear, AFC auto on
    RssiThresh = -110, # dBm RSSI threshold
)

paramChanger = rfmparam.ParamChanger(rfm, event, rfmlock,
    [
        rfmparam.PARAM_TX35,
        rfmparam.PARAM_TX29,
        rfmparam.PARAM_BRESSER,
        rfmparam.PARAM_EC3K
    ]
)

def getCachePayload(id):
    if not (id in cache) or ((datetime.now() - cache[id]["ts"]).total_seconds() > 300):
        return None

    payload = cache[id]["payload"]

    sensorConfig = None
    for csens in config["sensors"]:
        if id == csens["id"]:
            sensorConfig = csens
            break

    if sensorConfig is not None:
        payload["room"] = sensorConfig["name"]
        if ('T' in payload) and ('tMax' in sensorConfig or 'tMin' in sensorConfig):
            payload["tStatus"] = "ok"

            if ('tMax' in sensorConfig) and (payload["T"] > sensorConfig["tMax"]):
                payload["tStatus"] = "high"

            if ('tMin' in sensorConfig) and (payload["T"] < sensorConfig["tMin"]):
                payload["tStatus"] = "low"

        outPayload = getCachePayload(sensorConfig["idOutside"]) if 'idOutside' in sensorConfig else None
        if outPayload and ('T' in outPayload):
            payload["Toutside"] = outPayload["T"]

        if ('RH' in payload):
            if (outPayload is not None) and ('AH' in outPayload):
                payload["AHratio"] = round((outPayload["AH"] / payload["AH"] - 1) * 100)
                payload["RHvent"] = round(outPayload["VP"] / payload["SVP"] * 100)

            if ('rhMax' in sensorConfig) and (payload["RH"] > sensorConfig["rhMax"]):
                #too wet!
                payload["rhStatus"] = "high"
                if "AHratio" in payload:
                    if payload["AHratio"] <= -10:
                        payload["window"] = "open"
                    elif payload["AHratio"] >= 10:
                        payload["window"] = "close"

            if ('rhMin' in sensorConfig) and (payload["RH"] < sensorConfig["rhMin"]):
                #too dry
                payload["rhStatus"] = "low"
                if "AHratio" in payload:
                    if payload["AHratio"] >= 10:
                        payload["window"] = "open"
                    elif payload["AHratio"] <= -10:
                        payload["window"] = "close"

            if 'rhStatus' not in payload and ('rhMin' in sensorConfig or 'rhMax' in sensorConfig):
                payload["rhStatus"] = "ok"

            if 'Tsurf' in sensorConfig:
                aw = round(climatools.calcAw(payload['T'], payload['RH'], sensorConfig['Tsurf']))
                if aw > 100:
                    aw = 100
                payload["aw"] = aw
                awWarn = sensorConfig["awWarn"] if 'awWarn' in sensorConfig else 80
                payload["awStatus"] = 'high' if aw >= awWarn else 'ok'

    return payload

class MyHttpRequestHandler(BaseHTTPRequestHandler):
    def getdata(self):
        self.send_response(200)
        self.send_header('Content-type', 'application/json')
        self.end_headers()
        resp = {"sensors": []}
        idlist = []

        lock.acquire()
        for csens in config["sensors"]:
            id = csens["id"]
            payload = getCachePayload(id)
            if payload is not None:
                idlist.append(id)
            else:
                payload = {"room": csens["name"], "id": id}
            resp["sensors"].append(payload)

        for id in cache:
            if id in idlist:
                continue

            payload = getCachePayload(id)
            if payload:
                resp["sensors"].append(payload)

        lock.release()

        self.wfile.write(json.dumps(resp).encode())

    def do_GET(self):
        url = urlparse(self.path)
        p = url.path
        q = parse_qs(url.query)

        if p == '/data':
            self.getdata()

        elif p == '/config':
            self.send_response(200)
            self.send_header('Content-type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps(config).encode())

        elif p == '/':
            self.send_response(200)
            self.send_header('Content-type', 'text/html')
            self.end_headers()

            with open(script_dir + '/index.html', 'rb') as file:
                self.wfile.write(file.read())

        elif p == '/history':
            try:
                dblock.acquire()
                cur = sql.cursor()
                cur.execute(F"SELECT ts, t, rh, ah from sensors WHERE id='{q['id'][0]}' AND ts >= (datetime('now', '-6 hours', 'localtime')) ORDER BY ts")
                rows = cur.fetchall()
                print("ROWS: ", rows)
                res = []
                for row in rows:
                    res.append({
                        "ts": row[0],
                        "T": row[1],
                        "RH": row[2],
                        "AH": row[3]
                    })
                dblock.release()
                self.send_response(200)
                self.send_header('Content-type', 'application/json')
                self.end_headers()
                self.wfile.write(json.dumps(res).encode())
            except Exception as e:
                print(e)
                return self.send_error(404, self.responses.get(404)[0])
        else:
            return self.send_error(404, self.responses.get(404)[0])

    def do_POST(self):
        url = urlparse(self.path)
        path = url.path
        if path == '/config':
            content_len = int(self.headers.get('content-length'))
            global config
            config = json.loads(self.rfile.read(content_len))
            global script_dir
            with open(script_dir + "/868gw.conf", "w") as jfile:
                jfile.write(json.dumps(config))
                jfile.close()
            global reloadConf
            reloadConf = True
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'')

        elif path == '/hadiscovery':
            content_len = int(self.headers.get('content-length', 0))
            body = json.loads(self.rfile.read(content_len)) if content_len else {}
            id = body.get("id")

            status = 200
            result = {"published": 0}

            if not id:
                status = 400
                result["error"] = "missing sensor id"
            elif mqttClient is None:
                status = 503
                result["error"] = "MQTT client not available"
            else:
                lock.acquire()
                try:
                    sensor = cache[id]["sensor"] if id in cache and "sensor" in cache[id] else None
                    if sensor is None:
                        status = 404
                        result["error"] = "sensor not received yet"
                    else:
                        room = None
                        for csens in config["sensors"]:
                            if csens["id"] == id:
                                room = csens["name"]
                                break

                        discoveryPaths = sensor.getDiscoveryPaths(
                            getTopic(sensor),
                            room,
                            nodePrefix = "raspyrfm",
                            deviceIdentifier = "raspyrfm_868gw",
                            deviceName = "RaspyRFM 868gw"
                        )
                        for disc in discoveryPaths:
                            topic = disc.get("topic")
                            payloadData = disc.get("payload")
                            if not topic or payloadData is None:
                                continue
                            mqttClient.publish(topic, json.dumps(payloadData), 2, True)
                            result["published"] += 1
                        print("send discovery for", id)
                finally:
                    lock.release()

            self.send_response(status)
            self.send_header('Content-type', 'application/json')
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())


class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    def __init__(self, server_address, RequestHandlerClass):
        self.allow_reuse_address = True
        socketserver.TCPServer.__init__(self, server_address, RequestHandlerClass, bind_and_activate=False)
        self.server_bind()
        self.server_activate()
    pass

p = config["webport"] if "webport" in config else 8080
server = Server(('0.0.0.0', p), MyHttpRequestHandler)
server_thread = threading.Thread(target=server.serve_forever)
server_thread.daemon = True
server_thread.start()

p = config["apiport"] if "apiport" in config else 1991
apisrv = apiserver.ApiServer(p)

def getTopic(sensor):
    if "mqtt" in config and "basetopic" in config["mqtt"]:
        topic = config["mqtt"]["basetopic"]
    else:
        topic = "home"
    topic += "/" + sensor.getClass() + "/" + sensor.getId()
    return topic

while 1:
    if reloadConf:
        reloadConf = False
        with open(script_dir + "/868gw.conf") as jfile:
            config = json.load(jfile)
        jfile.close()

    event.wait()
    rfmlock.acquire()
    try:
        rxData = rfm.receive(paramChanger.rxLen())
    except Exception as ex:
        print("RFM receive error:", ex)
        rxData = None
    finally:
        rfmlock.release()

    if rxData == None:
        continue

    try:
        sensor = sensors.decode(rxData)
        if not sensor:
            continue
        print(rxData)
        print(sensor)
        sensorValues = sensor.getValues()
        payload = {}
        for k in sensorValues:
             payload[k] = sensorValues[k][0]

        id = sensor.getId()
        payload["id"] = id
        payload["type"] = sensor.getType()
        payload["class"] = sensor.getClass()

    except Exception as e:
        print("EXCEPT!", e)
        continue

    lock.acquire()

    if not id in cache:
        cache[id] = {}
    cache[id]["payload"] = payload
    cache[id]["ts"] = datetime.now()
    cache[id]["sensor"] = sensor

    payload = getCachePayload(id)

    apipayl = {
        "decode": [{
            "protocol": sensor.getType(),
            "params": payload,
            "class": sensor.getClass()
        }]
    }
    apisrv.send(apipayl)

    lock.release()

    vals = sensor.getDbValues()

    if sql:
        if 'T' in vals:
            cursor = sql.cursor()
            id = payload['id']

            cursor.execute(F"SELECT * from sensors WHERE id='{id}' and ts > datetime('now', '-2 minutes', 'localtime')")
            if len(cursor.fetchall()) == 0:
                T = vals['T'][0]
                RH = vals['RH'][0] if 'RH' in vals else "null"
                AH = vals['AH'][0] if 'AH' in vals else "null"
                cursor.execute(F"INSERT INTO sensors(id, t, rh, ah) VALUES('{id}', {T}, {RH}, {AH})")
                sql.commit()

    if influxClient:
        try:
            measurement = config["influxdb"]["measurement"] if "measurement" in config["influxdb"] else ""
            if measurement == "":
                measurement = sensor.getClass()

            wr = {
                "measurement": measurement,
                "fields": {},
                "tags": {"sensor": payload["id"] if not ("room" in payload) else payload["room"]}
            }
            for key in vals:
               wr["fields"][key] = vals[key][0]

            influxClient.write_points([wr])

        except Exception as ex:
            print("Error writing to influxdb1:", ex)

    if influxClient2:
        try:
            point = (
                Point(measurement)
                .tag("sensor", payload["id"] if not ("room" in payload) else payload["room"])
            )
            for key in vals:
               point.field(key, vals[key][0])

            influxapi.write(bucket=config["influxdb2"]["bucket"], org=config["influxdb2"]["org"], record=point)

        except Exception as ex:
            print("Error writing to influxdb2:", ex)

    if mqttClient:
        try:
            mqttClient.publish(getTopic(sensor), json.dumps(payload))
        except:
            print("Error writing to MQTT!")
