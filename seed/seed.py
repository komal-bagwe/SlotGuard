import json
import os
import random
import sys
import time
from datetime import datetime, timedelta
from datetime import time as dtime
from pathlib import Path
from zoneinfo import ZoneInfo
import requests

BASE = os.getenv("BASE_URL", "http://localhost:8080/fhir")
HERE = Path(__file__).parent
DATA_FILE = HERE / "seed_data.json"
OUTPUT_FILE = HERE / "seed_output.json"

SYS_DOCTOR = "http://slotguard.dev/doctor"
SYS_SCHEDULE = "http://slotguard.dev/schedule"
SYS_SLOT = "http://slotguard.dev/slot"
SYS_MRN = "http://slotguard.dev/mrn"
SYS_APPT = "http://slotguard.dev/appointment"

FHIR_JSON = "application/fhir+json"

def wait_hapi(max_wait_s=120):
    print(f"Waiting for HAPI at {BASE} ...")
    deadline = time.time() + max_wait_s
    attempt = 0
    while time.time() < deadline:
        attempt += 1
        try:
            r = requests.get(f"{BASE}/metadata", timeout=5)
            if r.status_code == 200:
                print(f"HAPI is up (attempt {attempt})\n")
                return
            print(f"  attempt {attempt}: HTTP {r.status_code}")
        except requests.RequestException as e:
            print(f"  attempt {attempt}: not reachable yet ({e.__class__.__name__})")
        time.sleep(3)
    print("HAPI did not come up in time. Is the container running?")
    sys.exit(1)

def create_if_not_exists(resource_type, body, system, value):
    headers = {
        "Content-Type": FHIR_JSON,
        "If-None-Exist": f"identifier={system}|{value}",
    }
    resp = requests.post(f"{BASE}/{resource_type}", json=body, headers=headers, timeout=10)

    if resp.status_code == 201:
        status = "created"
    elif resp.status_code == 200:
        status = "existed"
    else:
        print(f"[ERROR] {resource_type} {value}: HTTP {resp.status_code}")
        print(resp.text)
        sys.exit(1)

    resource_id = resp.json()["id"]
    print(f"  [{status}] {resource_type} {value} -> id {resource_id}")
    return resource_id


def mark_slot_busy(slot_id):
    r = requests.get(f"{BASE}/Slot/{slot_id}", timeout=10)
    if r.status_code != 200:
        print(f"[ERROR] read Slot/{slot_id}: HTTP {r.status_code}")
        print(r.text)
        sys.exit(1)

    slot = r.json()
    if slot.get("status") == "busy":
        print(f"  [existed] Slot/{slot_id} already busy")
        return

    slot["status"] = "busy"
    headers = {"Content-Type": FHIR_JSON}
    etag = r.headers.get("ETag")
    if etag:
        headers["If-Match"] = etag  # reject the write if someone changed it since we read it

    put = requests.put(f"{BASE}/Slot/{slot_id}", json=slot, headers=headers, timeout=10)
    if put.status_code not in (200, 201):
        print(f"[ERROR] update Slot/{slot_id}: HTTP {put.status_code}")
        print(put.text)
        sys.exit(1)
    print(f"  [updated] Slot/{slot_id} -> busy")


def parse_hhmm(text):
    hours, minutes = text.split(":")
    return dtime(int(hours), int(minutes))

def seed_doctors(doctors):
    print("1) Doctors")
    result = {}
    for d in doctors:
        body = {
            "resourceType": "Practitioner",
            "identifier": [{"system": SYS_DOCTOR, "value": d["key"]}],
            "name": [{"family": d["family"], "given": [d["given"]], "prefix": ["Dr."]}],
        }
        doctor_id = create_if_not_exists("Practitioner", body, SYS_DOCTOR, d["key"])
        result[d["key"]] = {
            "practitioner_id": doctor_id,
            "name": f"Dr. {d['given']} {d['family']}",
            "specialty": d["specialty"],
        }
    print()
    return result


def seed_schedules(doctors_out):
    print("2) Schedules")
    for doc_key, doc in doctors_out.items():
        sched_key = f"sched-{doc_key}"
        body = {
            "resourceType": "Schedule",
            "identifier": [{"system": SYS_SCHEDULE, "value": sched_key}],
            "active": True,
            "actor": [{"reference": f"Practitioner/{doc['practitioner_id']}"}],
            "specialty": [{"text": doc["specialty"]}],
        }
        doc["schedule_id"] = create_if_not_exists("Schedule", body, SYS_SCHEDULE, sched_key)
    print()


def seed_slots(doctors_out, clinic):
    print("3) Slots")
    tz = ZoneInfo(clinic["timezone"])
    today = datetime.now(tz).date()
    step = timedelta(minutes=clinic["slot_minutes"])
    day_start = parse_hhmm(clinic["day_start"])
    day_end = parse_hhmm(clinic["day_end"])

    slots = []
    for doc_key, doc in doctors_out.items():
        for offset in clinic["days_ahead"]:
            day = today + timedelta(days=offset)
            start = datetime.combine(day, day_start, tzinfo=tz)
            end_of_day = datetime.combine(day, day_end, tzinfo=tz)

            while start + step <= end_of_day:
                end = start + step
                slot_key = f"slot-{doc_key}-{start.strftime('%Y%m%dT%H%M')}"
                body = {
                    "resourceType": "Slot",
                    "identifier": [{"system": SYS_SLOT, "value": slot_key}],
                    "schedule": {"reference": f"Schedule/{doc['schedule_id']}"},
                    "status": "free",
                    "start": start.isoformat(),  # e.g. 2026-12-04T09:00:00-05:00
                    "end": end.isoformat(),
                }
                slot_id = create_if_not_exists("Slot", body, SYS_SLOT, slot_key)
                slots.append({
                    "slot_id": slot_id,
                    "key": slot_key,
                    "doctor": doc_key,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "status": "free",
                })
                start = end
    print()
    return slots


def seed_patients(patients):
    print("4) Patients")
    result = {}
    for p in patients:
        body = {
            "resourceType": "Patient",
            "identifier": [{"system": SYS_MRN, "value": p["mrn"]}],
            "name": [{"family": p["family"], "given": [p["given"]]}],
            "gender": p["gender"],
            "birthDate": p["birthDate"],
            "telecom": [{"system": "phone", "value": p["phone"]}],
        }
        patient_id = create_if_not_exists("Patient", body, SYS_MRN, p["mrn"])
        result[p["mrn"]] = {
            "patient_id": patient_id,
            "name": f"{p['given']} {p['family']}",
            "birthDate": p["birthDate"],
        }
    print()
    return result


def seed_appointments(slots, doctors_out, patients_out, clinic):
    print("5) Pre-booked appointments")
    rng = random.Random(clinic["random_seed"])  # same picks every run
    count = int(len(slots) * clinic["prebook_ratio"])
    chosen = rng.sample(slots, count)
    patient_mrns = list(patients_out.keys())

    appointments = []
    for slot in chosen:
        mrn = rng.choice(patient_mrns)
        patient_id = patients_out[mrn]["patient_id"]
        doctor_id = doctors_out[slot["doctor"]]["practitioner_id"]
        appt_key = f"seed-appt-{slot['key']}"
        body = {
            "resourceType": "Appointment",
            "identifier": [{"system": SYS_APPT, "value": appt_key}],
            "status": "booked",
            "slot": [{"reference": f"Slot/{slot['slot_id']}"}],
            "start": slot["start"],
            "end": slot["end"],
            "participant": [
                {"actor": {"reference": f"Patient/{patient_id}"}, "status": "accepted"},
                {"actor": {"reference": f"Practitioner/{doctor_id}"}, "status": "accepted"},
            ],
        }
        appt_id = create_if_not_exists("Appointment", body, SYS_APPT, appt_key)
        mark_slot_busy(slot["slot_id"])
        slot["status"] = "busy"
        appointments.append({"appointment_id": appt_id, "slot_id": slot["slot_id"], "patient_mrn": mrn})
    print()
    return appointments



def main():
    with open(DATA_FILE) as f:
        data = json.load(f)
    clinic = data["clinic"]

    wait_hapi()

    doctors_out = seed_doctors(data["doctors"])
    seed_schedules(doctors_out)
    slots = seed_slots(doctors_out, clinic)
    patients_out = seed_patients(data["patients"])
    appointments = seed_appointments(slots, doctors_out, patients_out, clinic)

    output = {
        "hapi_base_url": BASE,
        "doctors": doctors_out,
        "patients": patients_out,
        "slots": slots,
        "appointments": appointments,
    }
    with open(OUTPUT_FILE, "w") as f:
        json.dump(output, f, indent=2)

    free = sum(1 for s in slots if s["status"] == "free")
    print("Summary")
    print(f"  {len(doctors_out)} doctors, {len(doctors_out)} schedules")
    print(f"  {len(slots)} slots ({len(slots) - free} booked, {free} free)")
    print(f"  {len(patients_out)} patients")
    print(f"  ids written to {OUTPUT_FILE}")
    first_doc = next(iter(doctors_out.values()))
    print(f"\nCheck in browser: {BASE}/Slot?schedule=Schedule/{first_doc['schedule_id']}&status=free&_count=100")

if __name__ == "__main__":
    main()