"""Corrected CIC-IDS2017 connections for the anomaly detectors.

Five days of simulated office traffic, extracted and labelled again by Liu et al.
("Error Prevalence in NIDS Datasets", IEEE CNS 2022). Monday has no attacks.

The archive is 344 MB and states no licence, so it is not in this repository.
Download it from SOURCE into data/cicids2017/, which git ignores.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from zipfile import ZipFile

import numpy as np
import pandas as pd

SOURCE = "https://intrusion-detection.distrinet-research.be/CNS2022/Datasets/CICIDS2017_improved.zip"
ARCHIVE = Path("data/cicids2017/CICIDS2017_improved.zip")
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday")
# No time-to-live values were recorded, so sttl and dttl have no counterpart here.
MEASUREMENTS = ("sbytes", "dbytes", "spkts", "dpkts", "dur", "rate", "sload", "dload")
COLUMNS = {
    "id": "id", "Flow ID": "flow_id", "Timestamp": "time",
    # Payload only. The header totals overflow in this release, so they cannot be added.
    "Total Length of Fwd Packet": "sbytes", "Total Length of Bwd Packet": "dbytes",
    "Total Fwd Packet": "spkts", "Total Bwd packets": "dpkts",
    "Flow Duration": "dur",
    "Label": "attack_cat", "Attempted Category": "attempted",
}
# The authors list this flow as an artefact of the extractor, not a real connection.
NOT_A_CONNECTION = "8.6.0.1-8.0.6.4-0-0-0"
# Payload of a full Ethernet packet, in bytes.
FULL_PACKET = 1460


def _read_day(archive, day):
    with ZipFile(archive) as files, files.open(f"{day}.csv") as handle:
        frame = pd.read_csv(handle, usecols=list(COLUMNS)).rename(columns=COLUMNS)
    frame = frame.loc[frame.flow_id != NOT_A_CONNECTION].drop(columns="flow_id")
    frame["day"] = day
    frame["time"] = pd.to_datetime(frame.time)
    frame["dur"] = frame.dur/1e6
    # Recording merged many packets, in 48% of attacks but 1.5% of normal connections.
    # Split them again, or attacks would stand out for a reason unrelated to the attack.
    for packets, size in (("spkts", "sbytes"), ("dpkts", "dbytes")):
        frame[packets] = np.maximum(frame[packets], np.ceil(frame[size]/FULL_PACKET)).astype("int64")
    # Speeds are undefined without a duration; zero marks them, as in UNSW-NB15.
    for speed, amount in (("rate", frame.spkts+frame.dpkts), ("sload", 8*frame.sbytes), ("dload", 8*frame.dbytes)):
        frame[speed] = (amount/frame.dur.where(frame.dur > 0)).fillna(0)
    # An attempted attack had no malicious effect; the authors advise counting it as normal.
    frame["attempted"] = frame.attempted != -1
    frame["label"] = ((frame.attack_cat != "BENIGN") & ~frame.attempted).astype("int8")
    frame["attack_cat"] = frame.attack_cat.where(frame.label == 1, "Normal")
    return frame


def load_cicids2017(archive):
    """Return all five days under the project's measurement names, in seconds, bytes and bits/s."""
    if not Path(archive).is_file():
        raise FileNotFoundError(f"{archive} is missing. Download it (344 MB) from {SOURCE}")
    with ThreadPoolExecutor(len(DAYS)) as pool:
        days = list(pool.map(lambda day: _read_day(archive, day), DAYS))
    return pd.concat(days, ignore_index=True)
