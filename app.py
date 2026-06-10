from flask import Flask, jsonify, send_from_directory
import threading
import time
import os
import pty
import re

app = Flask(__name__)

CSV_FILE = "/tmp/enb_metrics.csv"
SRSENB_PATH = "/usr/local/bin/srsenb"

latest_metrics = {
    "time": 0,
    "nof_ue": 0,
    "dl_brate": 0,
    "ul_brate": 0,
    "proc_rmem": 0,
    "proc_rmem_kB": 0,
    "proc_vmem_kB": 0,
    "sys_mem": 0,
    "system_load": 0,
    "thread_count": 0,
    "cpu_0": 0,
    "cpu_1": 0,
    "cpu_2": 0,
    "cpu_3": 0,
    "cpu_4": 0,
    "cpu_5": 0,
    "cpu_6": 0,
    "cpu_7": 0,
    # trace metrics
    "pci": 0,
    "rnti": 0,
    "cqi": 0,
    "ri": 0,
    "dl_mcs": 0,
    "dl_bler": 0,
    "ul_mcs": 0,
    "ul_bler": 0,
    "phr": 0,
    "bsr": 0.0
}

last_trace_time = 0.0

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

trace_pattern = re.compile(
    r"^lte\s+"
    r"(\d+)\s+"          # pci
    r"(\d+)\s+"          # rnti
    r"(\d+)\s+"          # cqi
    r"(\d+)\s+"          # ri
    r"(\d+)\s+"          # dl mcs
    r"(\S+)\s+"          # dl brate
    r"(\d+)\s+"          # dl ok
    r"(\d+)\s+"          # dl nok
    r"(\d+)%\s+\|\s+"    # dl bler
    r"(\S+)\s+"          # pusch
    r"(\S+)\s+"          # pucch
    r"(\d+)\s+"          # phr
    r"(\d+)\s+"          # ul mcs
    r"(\S+)\s+"          # ul brate
    r"(\d+)\s+"          # ul ok
    r"(\d+)\s+"          # ul nok
    r"(\d+)%\s+"         # ul bler
    r"(\S+)"             # bsr
)

lock = threading.Lock()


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


def parse_csv_line(line):
    global latest_metrics, last_trace_time

    line = line.strip()
    if not line:
        return

    fields = line.split(";")
    if len(fields) < 18 or fields[0] == "time":
        return

    try:
        data = {
            "time": safe_int(fields[0]),
            "nof_ue": safe_int(fields[1]),
            "dl_brate": safe_float(fields[2]) / 1e6,
            "ul_brate": safe_float(fields[3]) / 1e6,
            "proc_rmem": safe_float(fields[4]),
            "proc_rmem_kB": safe_float(fields[5]),
            "proc_vmem_kB": safe_float(fields[6]),
            "sys_mem": safe_float(fields[7]),
            "system_load": safe_float(fields[8]),
            "thread_count": safe_int(fields[9]),
            "cpu_0": safe_float(fields[10]),
            "cpu_1": safe_float(fields[11]),
            "cpu_2": safe_float(fields[12]),
            "cpu_3": safe_float(fields[13]),
            "cpu_4": safe_float(fields[14]),
            "cpu_5": safe_float(fields[15]),
            "cpu_6": safe_float(fields[16]),
            "cpu_7": safe_float(fields[17]),
        }

        with lock:
            # If trace is active, prioritize trace data for UE and bitrates
            if last_trace_time > 0 and (time.time() - last_trace_time <= 4.0):
                for k, v in data.items():
                    if k not in ["nof_ue", "dl_brate", "ul_brate"]:
                        latest_metrics[k] = v
            else:
                latest_metrics.update(data)

    except Exception as e:
        print("Parse error:", e)


def csv_watcher():
    """
    Read the latest complete line from CSV file robustly
    """
    while True:
        try:
            if not os.path.exists(CSV_FILE):
                time.sleep(1)
                continue

            with open(CSV_FILE, "r") as f:
                lines = f.readlines()

            # Find the latest valid complete line from the end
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
            print("Watcher error:", e)
            time.sleep(1)


def trace_watcher(fd):
    global latest_metrics, last_trace_time
    buffer = ""
    trace_enabled = False

    while True:
        try:
            data = os.read(fd, 4096)
            if not data:
                break
            text = data.decode(errors="ignore")

            buffer += text

            # Enable trace automatically when UE connects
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
                # Print general logs, but omit high-frequency lte traces to prevent terminal lag
                if not line_str.startswith("lte") and not line_str.startswith("pci"):
                    print(line, flush=True)

                match = trace_pattern.match(line_str)
                if not match:
                    continue

                (
                    pci,
                    rnti,
                    cqi,
                    ri,
                    dl_mcs,
                    dl_brate_val,
                    dl_ok,
                    dl_nok,
                    dl_bler,
                    pusch,
                    pucch,
                    phr,
                    ul_mcs,
                    ul_brate_val,
                    ul_ok,
                    ul_nok,
                    ul_bler,
                    bsr
                ) = match.groups()

                last_trace_time = time.time()

                metrics_update = {
                    "nof_ue": 1,
                    "pci": int(pci),
                    "rnti": int(rnti),
                    "cqi": int(cqi),
                    "ri": int(ri),
                    "dl_mcs": int(dl_mcs),
                    "dl_brate": parse_brate(dl_brate_val),
                    "dl_bler": int(dl_bler),
                    "ul_mcs": int(ul_mcs),
                    "ul_brate": parse_brate(ul_brate_val),
                    "ul_bler": int(ul_bler),
                    "phr": int(phr),
                    "bsr": float(bsr)
                }

                with lock:
                    latest_metrics.update(metrics_update)

        except Exception as e:
            print("Trace watcher error:", e)
            time.sleep(1)


@app.route("/")
def index():
    return send_from_directory(".", "index.html")


@app.route("/metrics")
def metrics():
    global last_trace_time
    with lock:
        # Reset trace metrics if no new trace is received for 4 seconds
        if last_trace_time > 0 and (time.time() - last_trace_time > 4.0):
            latest_metrics["nof_ue"] = 0
            latest_metrics["dl_brate"] = 0.0
            latest_metrics["ul_brate"] = 0.0
            latest_metrics["rnti"] = 0
            latest_metrics["cqi"] = 0
            latest_metrics["ri"] = 0
            latest_metrics["dl_mcs"] = 0
            latest_metrics["dl_bler"] = 0
            latest_metrics["ul_mcs"] = 0
            latest_metrics["ul_bler"] = 0
            latest_metrics["phr"] = 0
            latest_metrics["bsr"] = 0.0
            last_trace_time = 0.0
        return jsonify(latest_metrics)


if __name__ == "__main__":
    # Start srsenb using pseudo-terminal (PTY)
    pid, fd = pty.fork()

    if pid == 0:
        # Child process runs srsenb with highest priority
        os.execvp("nice", ["nice", "-n", "-20", SRSENB_PATH])
    else:
        # Parent process runs watcher threads and Flask web server
        threading.Thread(
            target=csv_watcher,
            daemon=True
        ).start()

        threading.Thread(
            target=trace_watcher,
            args=(fd,),
            daemon=True
        ).start()

        import logging
        log = logging.getLogger('werkzeug')
        log.setLevel(logging.ERROR)

        app.run(
            host="0.0.0.0",
            port=5000,
            debug=False,
            threaded=True
        )
