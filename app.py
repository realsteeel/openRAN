"""
app.py — OpenRAN Dashboard Backend
Supports dual-mode: LTE (srsenb) and LoRa (GNU Radio GRC)
Toggle via POST /api/mode  {"mode": "lte" | "lora"}
"""

from flask import Flask, jsonify, send_from_directory, request
import threading
import time
import os
import pty
import re
import signal
import subprocess
import json

# ── Optional ZMQ for LoRa metrics ──────────────────────────────────────────
try:
    import zmq
    ZMQ_AVAILABLE = True
except ImportError:
    ZMQ_AVAILABLE = False

app = Flask(__name__)

# ── Paths ───────────────────────────────────────────────────────────────────
BASE_DIR      = os.path.dirname(os.path.abspath(__file__))
SRSENB_PATH   = "/usr/local/bin/srsenb"
LORA_GRC_PATH = os.path.join(BASE_DIR, "LoRa.py")  # Path dinamis ke file LoRa.py di folder yang sama
ZMQ_ADDRESS       = "tcp://127.0.0.1:5555"             # ZMQ Message PUB Sink — decoded LoRa PDU
ZMQ_POWER_ADDRESS = "tcp://127.0.0.1:5556"             # ZMQ PUB Sink — raw float power stream (RSSI proxy)
CSV_FILE          = "/tmp/enb_metrics.csv"

# ── UHD Images Directory Configuration ──────────────────────────────────────
os.environ["UHD_IMAGES_DIR"] = "/usr/share/uhd/4.9.0/images" # diubah ketika ada di komputer baru menyesuaikan dengan environmentnya


# ── Global state ─────────────────────────────────────────────────────────────
lock = threading.Lock()

current_mode   = "lte"   # "lte" | "lora"
mode_status    = "stopped"  # "stopped" | "starting" | "running" | "stopping" | "error"
mode_error_msg = ""

# ─ Process handles ───────────────────────────────────────────────────────────
lte_pid   = None
lte_fd    = None
lora_proc = None          # subprocess.Popen untuk GNU Radio

last_trace_time = 0.0

# ── LTE metrics ─────────────────────────────────────────────────────────────
lte_metrics = {
    "time": 0, "nof_ue": 0,
    "dl_brate": 0.0, "ul_brate": 0.0,
    "proc_rmem": 0, "proc_rmem_kB": 0, "proc_vmem_kB": 0,
    "sys_mem": 0, "system_load": 0, "thread_count": 0,
    "cpu_0": 0, "cpu_1": 0, "cpu_2": 0, "cpu_3": 0,
    "cpu_4": 0, "cpu_5": 0, "cpu_6": 0, "cpu_7": 0,
    "pci": 0, "rnti": 0, "cqi": 0, "ri": 0,
    "dl_mcs": 0, "dl_bler": 0, "ul_mcs": 0, "ul_bler": 0,
    "phr": 0, "bsr": 0.0,
}

# ── LoRa metrics ─────────────────────────────────────────────────────────────
lora_metrics = {
    "node": "",
    "seq": 0,
    "freq": 0,
    "sf": 0,
    "bw": 0,
    "txPower": 0,
    "rssi": 0,
    "snr": 0.0,
    "packet_count": 0,
    "last_seen": 0,
    "location": "--",
    "uptime_sec": 0,
    "battery": 0.0,
    "soil_raw": 0,
    "soil_percent": 0.0,
    "cr": "--",
    "preamble": 0,
    "crc": False
}

# ── Regex ─────────────────────────────────────────────────────────────────────
trace_pattern = re.compile(
    r"^lte\s+"
    r"(\d+)\s+" r"(\d+)\s+" r"(\d+)\s+" r"(\d+)\s+"
    r"(\d+)\s+" r"(\S+)\s+"
    r"(\d+)\s+" r"(\d+)\s+" r"(\d+)%\s+\|\s+"
    r"(\S+)\s+" r"(\S+)\s+"
    r"(\d+)\s+" r"(\d+)\s+" r"(\S+)\s+"
    r"(\d+)\s+" r"(\d+)\s+" r"(\d+)%\s+"
    r"(\S+)"
)

# ─────────────────────────────────────────────────────────────────────────────
#  Helper utilities
# ─────────────────────────────────────────────────────────────────────────────

def parse_brate(value):
    value = value.strip()
    if value.lower() == "n/a":
        return 0.0
    try:
        if value.endswith("k"):
            return float(value[:-1]) / 1000.0
        elif value.endswith("M"):
            return float(value[:-1])
        else:
            return float(value) / 1_000_000.0
    except:
        return 0.0

def safe_float(v):
    try:
        return float(v)
    except:
        return 0.0

def safe_int(v):
    try:
        return int(float(v))
    except:
        return 0

# ─────────────────────────────────────────────────────────────────────────────
#  LTE — CSV + PTY trace watchers
# ─────────────────────────────────────────────────────────────────────────────

def parse_csv_line(line):
    global lte_metrics, last_trace_time
    line = line.strip()
    if not line:
        return
    fields = line.split(";")
    if len(fields) < 18 or fields[0] == "time":
        return
    try:
        data = {
            "time":        safe_int(fields[0]),
            "nof_ue":      safe_int(fields[1]),
            "dl_brate":    safe_float(fields[2]) / 1e6,
            "ul_brate":    safe_float(fields[3]) / 1e6,
            "proc_rmem":   safe_float(fields[4]),
            "proc_rmem_kB": safe_float(fields[5]),
            "proc_vmem_kB": safe_float(fields[6]),
            "sys_mem":     safe_float(fields[7]),
            "system_load": safe_float(fields[8]),
            "thread_count": safe_int(fields[9]),
            "cpu_0":  safe_float(fields[10]),
            "cpu_1":  safe_float(fields[11]),
            "cpu_2":  safe_float(fields[12]),
            "cpu_3":  safe_float(fields[13]),
            "cpu_4":  safe_float(fields[14]),
            "cpu_5":  safe_float(fields[15]),
            "cpu_6":  safe_float(fields[16]),
            "cpu_7":  safe_float(fields[17]),
        }
        with lock:
            if last_trace_time > 0 and (time.time() - last_trace_time <= 4.0):
                for k, v in data.items():
                    if k not in ["nof_ue", "dl_brate", "ul_brate"]:
                        lte_metrics[k] = v
            else:
                lte_metrics.update(data)
    except Exception as e:
        print("CSV parse error:", e)


def csv_watcher():
    while True:
        try:
            if current_mode != "lte" or not os.path.exists(CSV_FILE):
                time.sleep(1)
                continue
            with open(CSV_FILE, "r") as f:
                lines = f.readlines()
            for line in reversed(lines):
                line = line.strip()
                if not line:
                    continue
                fields = line.split(";")
                if len(fields) >= 18 and fields[0] != "time":
                    parse_csv_line(line)
                    break
            time.sleep(1)
        except Exception as e:
            print("CSV watcher error:", e)
            time.sleep(1)


def trace_watcher(fd):
    global lte_metrics, last_trace_time
    buffer = ""
    trace_enabled = False

    while True:
        try:
            data = os.read(fd, 4096)
            if not data:
                break
            text = data.decode(errors="ignore")
            buffer += text

            if (not trace_enabled) and ("User 0x" in text) and ("connected" in text):
                print("\n>>> UE detected. Sending 't'...\n", flush=True)
                os.write(fd, b"t\n")
                trace_enabled = True

            lines = buffer.splitlines()
            if not buffer.endswith("\n"):
                buffer = lines[-1]
                lines = lines[:-1]
            else:
                buffer = ""

            for line in lines:
                line_str = line.strip()
                if not line_str.startswith("lte") and not line_str.startswith("pci"):
                    print(line, flush=True)

                match = trace_pattern.match(line_str)
                if not match:
                    continue

                (pci, rnti, cqi, ri, dl_mcs, dl_brate_val,
                 dl_ok, dl_nok, dl_bler, pusch, pucch, phr,
                 ul_mcs, ul_brate_val, ul_ok, ul_nok, ul_bler, bsr) = match.groups()

                last_trace_time = time.time()
                metrics_update = {
                    "nof_ue": 1,
                    "pci": int(pci), "rnti": int(rnti),
                    "cqi": int(cqi), "ri": int(ri),
                    "dl_mcs": int(dl_mcs),
                    "dl_brate": parse_brate(dl_brate_val),
                    "dl_bler": int(dl_bler),
                    "ul_mcs": int(ul_mcs),
                    "ul_brate": parse_brate(ul_brate_val),
                    "ul_bler": int(ul_bler),
                    "phr": int(phr),
                    "bsr": safe_float(bsr),
                }
                with lock:
                    lte_metrics.update(metrics_update)

        except OSError:
            break
        except Exception as e:
            print("Trace watcher error:", e)
            time.sleep(1)


# ─────────────────────────────────────────────────────────────────────────────
#  LoRa — ZMQ SUB watcher
# ─────────────────────────────────────────────────────────────────────────────

def lora_zmq_watcher():
    global lora_metrics

    if not ZMQ_AVAILABLE:
        print("ZMQ not available — LoRa metrics will remain empty", flush=True)
        return

    context = zmq.Context()
    sock = context.socket(zmq.SUB)
    sock.setsockopt(zmq.SUBSCRIBE, b"")
    sock.setsockopt(zmq.RCVTIMEO, 1000)

    try:
        sock.connect(ZMQ_ADDRESS)
        print(f"LoRa ZMQ subscriber connected to {ZMQ_ADDRESS}", flush=True)
    except Exception as e:
        print(f"LoRa ZMQ connect error: {e}", flush=True)
        return

    while True:
        if current_mode != "lora":
            time.sleep(0.5)
            continue
        try:
            raw = sock.recv()
            try:
                import re, json

                # ── Tahap 1: Coba deserialisasi PMT untuk mendapat metadata RSSI/SNR ──
                rssi_val = None
                snr_val  = None
                payload  = None

                try:
                    import pmt
                    msg = pmt.deserialize_str(raw)
                    # gr-lora_sdr mengirim PMT pair: (metadata_dict . u8vector_payload)
                    if pmt.is_pair(msg):
                        # -- Ekstrak metadata (RSSI / SNR) dari car --
                        meta = pmt.car(msg)
                        if pmt.is_dict(meta):
                            # Debug: print all keys in the metadata dictionary
                            keys = pmt.dict_keys(meta)
                            key_list = []
                            for k in range(pmt.length(keys)):
                                key_str = pmt.symbol_to_string(pmt.nth(k, keys))
                                val = pmt.dict_ref(meta, pmt.nth(k, keys), pmt.PMT_NIL)
                                try:
                                    val_py = pmt.to_python(val)
                                except:
                                    val_py = "unparseable"
                                key_list.append(f"{key_str}:{val_py}")
                            print(f"[PMT META KEYS] {', '.join(key_list)}", flush=True)

                            def _pmt_get(d, key, default=None):
                                try:
                                    v = pmt.dict_ref(d, pmt.intern(key), pmt.PMT_NIL)
                                    if pmt.equal(v, pmt.PMT_NIL):
                                        return default
                                    return pmt.to_python(v)
                                except Exception:
                                    return default
                            rssi_val = _pmt_get(meta, "rssi")
                            snr_val  = _pmt_get(meta, "snr")
                            if rssi_val is None:
                                rssi_val = _pmt_get(meta, "loRa_rssi") or _pmt_get(meta, "RSSI")
                            if snr_val is None:
                                snr_val  = _pmt_get(meta, "loRa_snr") or _pmt_get(meta, "SNR")

                        # -- Ekstrak payload JSON dari cdr --
                        cdr = pmt.cdr(msg)
                        if pmt.is_u8vector(cdr):
                            blob_bytes = bytes(pmt.u8vector_elements(cdr))
                        elif pmt.is_blob(cdr):
                            blob_bytes = pmt.blob_data(cdr)
                        else:
                            blob_bytes = raw
                        json_text = blob_bytes.decode("utf-8", errors="ignore").strip()
                    else:
                        # Bukan pair — coba sebagai uniform vector atau string langsung
                        json_text = pmt.symbol_to_string(msg) if pmt.is_symbol(msg) else raw.decode("utf-8", errors="ignore").strip()
                except Exception:
                    # Fallback: pmt tidak tersedia / deserialisasi gagal — gunakan raw text
                    json_text = raw.decode("utf-8", errors="ignore").strip()

                # ── Tahap 2: Parsing JSON dari payload ──
                match = re.search(r'\{.*\}', json_text)
                if match:
                    dict_text = match.group(0)
                    try:
                        payload = json.loads(dict_text)
                    except Exception:
                        import ast
                        payload = ast.literal_eval(dict_text)

                    # Fallback regex untuk RSSI/SNR jika tidak ada di PMT metadata
                    if rssi_val is None:
                        m = re.search(r'"?rssi"?\s*[:.]\s*([-\d.]+)', json_text, re.IGNORECASE)
                        rssi_val = float(m.group(1)) if m else None
                    if snr_val is None:
                        m = re.search(r'"?snr"?\s*[:.]\s*([-\d.]+)', json_text, re.IGNORECASE)
                        snr_val = float(m.group(1)) if m else None

                    with lock:
                        lora_metrics["node"]         = payload.get("node_id", payload.get("node", lora_metrics["node"]))
                        lora_metrics["location"]     = payload.get("location", lora_metrics["location"])
                        lora_metrics["seq"]          = payload.get("seq", lora_metrics["seq"])
                        lora_metrics["freq"]         = payload.get("freq", lora_metrics["freq"])
                        lora_metrics["sf"]           = payload.get("sf", lora_metrics["sf"])
                        lora_metrics["bw"]           = payload.get("bw", lora_metrics["bw"])
                        lora_metrics["txPower"]      = payload.get("txPower", lora_metrics["txPower"])
                        lora_metrics["cr"]           = payload.get("cr", lora_metrics["cr"])
                        lora_metrics["preamble"]     = payload.get("preamble", lora_metrics["preamble"])
                        lora_metrics["crc"]          = payload.get("crc", lora_metrics["crc"])
                        lora_metrics["uptime_sec"]   = payload.get("uptime_sec", lora_metrics["uptime_sec"])
                        lora_metrics["battery"]      = payload.get("battery", lora_metrics["battery"])
                        lora_metrics["soil_raw"]     = payload.get("soil_raw", lora_metrics["soil_raw"])
                        lora_metrics["soil_percent"] = payload.get("soil_percent", lora_metrics["soil_percent"])
                        lora_metrics["rssi"]         = float(rssi_val) if rssi_val is not None else lora_metrics["rssi"]
                        lora_metrics["snr"]          = float(snr_val)  if snr_val  is not None else lora_metrics["snr"]
                        lora_metrics["packet_count"] += 1
                        lora_metrics["last_seen"]    = time.time()
                    print(f"[LoRa] seq={payload.get('seq')} rssi={lora_metrics['rssi']} snr={lora_metrics['snr']:.2f}", flush=True)
                else:
                    raise ValueError("JSON/Dictionary not found in received string")
            except Exception as e:
                with lock:
                    lora_metrics["raw"] = text
                    lora_metrics["packet_count"] += 1
                    lora_metrics["last_seen"] = time.time()
        except zmq.Again:
            pass
        except Exception as e:
            print("LoRa ZMQ watcher error:", e)
            time.sleep(1)


def lora_power_watcher():
    """
    Menerima raw float power stream dari GNU Radio (ZMQ Port 5556)
    untuk mengestimasi RSSI dan SNR.
    """
    global lora_metrics
    if not ZMQ_AVAILABLE:
        return

    import struct
    context = zmq.Context()
    sock = context.socket(zmq.SUB)
    sock.setsockopt(zmq.SUBSCRIBE, b"")
    sock.setsockopt(zmq.RCVTIMEO, 1000)

    try:
        sock.connect("tcp://127.0.0.1:5556")
        print("LoRa Power ZMQ subscriber connected to tcp://127.0.0.1:5556", flush=True)
    except Exception as e:
        print(f"LoRa Power ZMQ connect error: {e}", flush=True)
        return

    noise_floor = -100.0
    alpha_noise = 0.01
    signal_power = -100.0
    alpha_sig = 0.1

    while True:
        if current_mode != "lora":
            time.sleep(0.5)
            continue
        try:
            raw = sock.recv()
            num_floats = len(raw) // 4
            if num_floats == 0:
                continue
            
            floats = struct.unpack(f"{num_floats}f", raw)
            for val in floats:
                if not (-200.0 < val < 200.0):
                    continue
                
                signal_power = signal_power + alpha_sig * (val - signal_power)
                
                if val < noise_floor:
                    noise_floor = noise_floor + 0.1 * (val - noise_floor)
                else:
                    noise_floor = noise_floor + alpha_noise * (val - noise_floor)

            snr_val = signal_power - noise_floor
            if snr_val < 0.0: snr_val = 0.0
            
            rssi_val = signal_power - 30.0
            if rssi_val < -120.0: rssi_val = -120.0
            if rssi_val > -10.0: rssi_val = -10.0

            with lock:
                lora_metrics["rssi"] = round(rssi_val, 1)
                lora_metrics["snr"] = round(snr_val, 2)
        except zmq.Again:
            pass
        except Exception as e:
            print("LoRa Power watcher error:", e)
            time.sleep(1)


# ─────────────────────────────────────────────────────────────────────────────
#  Process management
# ─────────────────────────────────────────────────────────────────────────────

def _stop_lte():
    global lte_pid, lte_fd
    if lte_pid is not None:
        try:
            os.kill(lte_pid, signal.SIGTERM)
            time.sleep(2)
            try:
                os.kill(lte_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        except ProcessLookupError:
            pass
        lte_pid = None
        lte_fd  = None
    subprocess.call(["pkill", "-f", "srsenb"], stderr=subprocess.DEVNULL)


def _stop_lora():
    global lora_proc
    if lora_proc is not None:
        try:
            lora_proc.terminate()
            lora_proc.wait(timeout=5)
        except Exception:
            try:
                lora_proc.kill()
            except Exception:
                pass
        lora_proc = None
    subprocess.call(["pkill", "-f", "LoRa.py"], stderr=subprocess.DEVNULL)
    subprocess.call(["pkill", "-f", "gnuradio"],   stderr=subprocess.DEVNULL)


def _start_lte():
    global lte_pid, lte_fd, mode_status, mode_error_msg, last_trace_time

    if not os.path.exists(SRSENB_PATH):
        with lock:
            mode_status    = "error"
            mode_error_msg = f"srsenb not found at {SRSENB_PATH}"
        return

    try:
        pid, fd = pty.fork()
        if pid == 0:
            os.execvp("nice", ["nice", "-n", "-20", SRSENB_PATH])
        else:
            lte_pid = pid
            lte_fd  = fd
            last_trace_time = 0.0
            threading.Thread(target=trace_watcher, args=(fd,), daemon=True).start()
            with lock:
                mode_status    = "running"
                mode_error_msg = ""
    except Exception as e:
        with lock:
            mode_status    = "error"
            mode_error_msg = str(e)


def _start_lora():
    global lora_proc, mode_status, mode_error_msg, lora_metrics

    if not os.path.exists(LORA_GRC_PATH):
        with lock:
            mode_status    = "error"
            mode_error_msg = f"GNU Radio script not found at {LORA_GRC_PATH}"
        return

    try:
        env = os.environ.copy()
        env["UHD_IMAGES_DIR"] = "/usr/share/uhd/4.9.0/images"
        sudo_user = os.environ.get("SUDO_USER")
        
        if sudo_user:
            if "DISPLAY" not in env:
                env["DISPLAY"] = ":0"
            if "XAUTHORITY" not in env:
                env["XAUTHORITY"] = f"/home/{sudo_user}/.Xauthority"
        
        log_file = open("/tmp/lora_run.log", "w")
        
        if sudo_user:
            cmd = ["sudo", "-u", sudo_user, "env", f"DISPLAY={env['DISPLAY']}", f"XAUTHORITY={env['XAUTHORITY']}", f"UHD_IMAGES_DIR={env['UHD_IMAGES_DIR']}", "python3", LORA_GRC_PATH]
        else:
            cmd = ["python3", LORA_GRC_PATH]
            
        print(f"[Dashboard] Starting LoRa via command: {' '.join(cmd)}", flush=True)
        
        lora_proc = subprocess.Popen(
            cmd,
            stdout=log_file,
            stderr=log_file,
            env=env
        )
        
        # Wait a moment to check if the process dies immediately (e.g. GUI/X11 error)
        time.sleep(1.5)
        poll = lora_proc.poll()
        if poll is not None:
            # It crashed! Read log
            try:
                with open("/tmp/lora_run.log", "r") as f:
                    err_content = f.read()
            except Exception:
                err_content = "Could not read error log."
            print(f"[Dashboard] LoRa.py exited immediately with code {poll}.", flush=True)
            print(f"--- Error Log from LoRa.py ---\n{err_content}\n-----------------------------", flush=True)
            with lock:
                mode_status = "error"
                mode_error_msg = f"LoRa.py exited with code {poll}"
            return

        with lock:
            lora_metrics["packet_count"] = 0
            lora_metrics["last_seen"]    = 0
            mode_status    = "running"
            mode_error_msg = ""
    except Exception as e:
        print(f"[Dashboard] Error starting LoRa: {e}", flush=True)
        with lock:
            mode_status    = "error"
            mode_error_msg = str(e)


def _switch_mode(new_mode):
    global current_mode, mode_status

    print(f"\n[Dashboard] Initiating switch to {new_mode.upper()} mode...", flush=True)

    with lock:
        mode_status = "stopping"

    _stop_lte()
    _stop_lora()
    time.sleep(1)

    with lock:
        current_mode = new_mode
        mode_status  = "starting"

    if new_mode == "lte":
        print("[Dashboard] Starting LTE (srsenb)...", flush=True)
        _start_lte()
    else:
        print("[Dashboard] Starting LoRa (GNU Radio)...", flush=True)
        _start_lora()
        print("[Dashboard] LoRa mode is active and listening for packets.", flush=True)


# ─────────────────────────────────────────────────────────────────────────────
#  Flask routes
# ─────────────────────────────────────────────────────────────────────────────

@app.route("/")
def index():
    return send_from_directory(".", "index.html")


@app.route("/api/status")
def api_status():
    with lock:
        lora_active = (lora_metrics.get("last_seen", 0) > 0 and
                       time.time() - lora_metrics.get("last_seen", 0) < 10)
        return jsonify({
            "mode":       current_mode,
            "status":     mode_status,
            "error":      mode_error_msg,
            "lora_active": lora_active,
        })


@app.route("/api/mode", methods=["POST"])
def api_set_mode():
    data = request.get_json(force=True)
    new_mode = data.get("mode", "").lower()
    if new_mode not in ("lte", "lora"):
        return jsonify({"ok": False, "error": "mode must be 'lte' or 'lora'"}), 400

    with lock:
        if current_mode == new_mode and mode_status in ("running", "starting"):
            return jsonify({"ok": True, "message": f"Already in {new_mode} mode"})

    threading.Thread(target=_switch_mode, args=(new_mode,), daemon=True).start()
    return jsonify({"ok": True, "message": f"Switching to {new_mode}..."})


@app.route("/metrics")
def metrics_lte():
    """LTE metrics — backward-compatible with original dashboard."""
    global last_trace_time
    with lock:
        if last_trace_time > 0 and (time.time() - last_trace_time > 4.0):
            for k in ["nof_ue", "dl_brate", "ul_brate", "rnti", "cqi",
                      "ri", "dl_mcs", "dl_bler", "ul_mcs", "ul_bler", "phr", "bsr"]:
                lte_metrics[k] = 0 if k != "bsr" else 0.0
            last_trace_time = 0.0
        return jsonify(lte_metrics)


@app.route("/lora/metrics")
def metrics_lora():
    """LoRa metrics from GNU Radio ZMQ sink."""
    with lock:
        data = dict(lora_metrics)
    data["active"] = (data.get("last_seen", 0) > 0 and
                      time.time() - data.get("last_seen", 0) < 10)
    return jsonify(data)


# ─────────────────────────────────────────────────────────────────────────────
#  Startup
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    threading.Thread(target=csv_watcher,        daemon=True).start()
    threading.Thread(target=lora_zmq_watcher,   daemon=True).start()
    threading.Thread(target=lora_power_watcher, daemon=True).start()
    with lock:
        current_mode = "lte"
        mode_status  = "starting"
    _start_lte()

    import logging
    logging.getLogger("werkzeug").setLevel(logging.ERROR)

    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
