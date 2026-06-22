#!/usr/bin/env python3
"""
debug_pmt.py — Inspect raw PMT messages from GNU Radio LoRa ZMQ sink.
Run WHILE GNU Radio LoRa is active (but STOP app.py first so this can receive).

Usage:
    python3 debug_pmt.py
"""

import zmq
import sys

PORT = "tcp://127.0.0.1:5555"
NUM_MSGS = 3  # how many packets to inspect then exit

try:
    import pmt
    PMT_OK = True
    print("[INFO] pmt library available — full PMT deserialization enabled.")
except ImportError:
    PMT_OK = False
    print("[WARN] pmt library not found — will show raw bytes only.")

context = zmq.Context()
sock = context.socket(zmq.SUB)
sock.setsockopt(zmq.SUBSCRIBE, b"")
sock.setsockopt(zmq.RCVTIMEO, 10000)  # 10s timeout
sock.connect(PORT)
print(f"[INFO] Subscribed to {PORT}. Waiting for {NUM_MSGS} packet(s)...\n")

for i in range(NUM_MSGS):
    try:
        raw = sock.recv()
    except zmq.Again:
        print("[TIMEOUT] No message received within 10 seconds.")
        break

    print(f"{'='*60}")
    print(f"  Packet #{i+1}  |  Raw bytes: {len(raw)}")
    print(f"{'='*60}")

    # Always show raw text decode
    text = raw.decode("utf-8", errors="ignore")
    print(f"[RAW TEXT]: {repr(text[:300])}\n")

    if not PMT_OK:
        continue

    # Try PMT deserialization
    try:
        msg = pmt.deserialize_str(raw)
        print(f"[PMT TYPE]: {type(msg)}")
        print(f"  is_pair   : {pmt.is_pair(msg)}")
        print(f"  is_dict   : {pmt.is_dict(msg)}")
        print(f"  is_symbol : {pmt.is_symbol(msg)}")
        print(f"  is_vector : {pmt.is_vector(msg)}")

        if pmt.is_pair(msg):
            car = pmt.car(msg)
            cdr = pmt.cdr(msg)

            print(f"\n[CAR — metadata]:")
            print(f"  is_dict : {pmt.is_dict(car)}")
            print(f"  is_null : {pmt.is_null(car)}")

            if pmt.is_dict(car):
                # Iterate all keys in the PMT dict
                keys = pmt.dict_keys(car)
                n    = pmt.length(keys)
                print(f"  Keys ({n}):")
                for k in range(n):
                    key_pmt = pmt.nth(k, keys)
                    key_str = pmt.symbol_to_string(key_pmt)
                    val_pmt = pmt.dict_ref(car, key_pmt, pmt.PMT_NIL)
                    try:
                        val_py = pmt.to_python(val_pmt)
                    except Exception:
                        val_py = str(val_pmt)
                    print(f"    {key_str!r:20s} => {val_py!r}")
            else:
                try:
                    print(f"  Python value: {pmt.to_python(car)}")
                except Exception as e:
                    print(f"  (cannot convert: {e})")

            print(f"\n[CDR — payload]:")
            print(f"  is_u8vector : {pmt.is_u8vector(cdr)}")
            print(f"  is_blob     : {pmt.is_blob(cdr)}")

            if pmt.is_u8vector(cdr):
                blob_bytes = bytes(pmt.u8vector_elements(cdr))
                print(f"  Payload ({len(blob_bytes)} bytes): {blob_bytes.decode('utf-8', errors='ignore')[:300]}")
            elif pmt.is_blob(cdr):
                blob_bytes = pmt.blob_data(cdr)
                print(f"  Payload ({len(blob_bytes)} bytes): {blob_bytes.decode('utf-8', errors='ignore')[:300]}")
            else:
                try:
                    print(f"  Python value: {pmt.to_python(cdr)}")
                except Exception as e:
                    print(f"  (cannot convert: {e})")

        elif pmt.is_symbol(msg):
            print(f"[SYMBOL]: {pmt.symbol_to_string(msg)}")
        else:
            try:
                print(f"[VALUE]: {pmt.to_python(msg)}")
            except Exception as e:
                print(f"[ERROR converting to python]: {e}")

    except Exception as e:
        print(f"[PMT DESERIALIZE ERROR]: {e}")

    print()

sock.close()
context.term()
print("Done.")
