import os
import pty
import re
import time

SRSENB_PATH = "/usr/local/bin/srsenb"

# Set default UHD images directory for USRP
os.environ["UHD_IMAGES_DIR"] = "/usr/share/uhd/4.9.0/images"

trace_enabled = False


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


pid, fd = pty.fork()

if pid == 0:
    os.execvp(SRSENB_PATH, ["srsenb"])

else:
    buffer = ""

    while True:
        try:
            data = os.read(fd, 4096)

            text = data.decode(errors="ignore")

            print(text, end="")

            buffer += text

            # Aktifkan trace setelah UE connect
            if (not trace_enabled) and ("User 0x" in text) and ("connected" in text):
                print("\n>>> UE detected. Sending 't'...\n")

                os.write(fd, b"t\n")

                trace_enabled = True

            lines = buffer.splitlines()

            if not buffer.endswith("\n"):
                buffer = lines[-1]
                lines = lines[:-1]
            else:
                buffer = ""

            for line in lines:
                line = line.strip()

                match = trace_pattern.match(line)

                if not match:
                    continue

                (
                    pci,
                    rnti,
                    cqi,
                    ri,
                    dl_mcs,
                    dl_brate,
                    dl_ok,
                    dl_nok,
                    dl_bler,
                    pusch,
                    pucch,
                    phr,
                    ul_mcs,
                    ul_brate,
                    ul_ok,
                    ul_nok,
                    ul_bler,
                    bsr
                ) = match.groups()

                metrics = {
                    "nof_ue": 1,
                    "pci": int(pci),
                    "rnti": int(rnti),
                    "cqi": int(cqi),
                    "ri": int(ri),
                    "dl_mcs": int(dl_mcs),
                    "dl_brate": parse_brate(dl_brate),
                    "dl_bler": int(dl_bler),
                    "ul_mcs": int(ul_mcs),
                    "ul_brate": parse_brate(ul_brate),
                    "ul_bler": int(ul_bler),
                    "phr": int(phr),
                    "bsr": float(bsr)
                }

                print("\n=== PARSED METRICS ===")
                print(metrics)
                print("======================\n")

        except KeyboardInterrupt:
            break

        except Exception as e:
            print("Bridge error:", e)
            time.sleep(1)
