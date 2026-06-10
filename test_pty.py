import pty
import os
import time

pid, fd = pty.fork()

if pid == 0:
    os.execvp("/usr/local/bin/srsenb", ["srsenb"])
else:
    sent_trace = False

    while True:
        data = os.read(fd, 1024)

        text = data.decode(errors="ignore")
        print(text, end="")

        # Setelah UE connect, kirim t otomatis
        if (not sent_trace) and ("User 0x" in text) and ("connected" in text):
            print("\n>>> Sending 't' automatically...\n")

            os.write(fd, b"t\n")

            sent_trace = True

            time.sleep(1)
