from __future__ import annotations

import csv
import io
import json
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import unquote


URGENCY_ORDER = ("Emergency", "Urgent", "Routine")
URGENCY_RANK = {category: rank for rank, category in enumerate(URGENCY_ORDER)}


def parse_arrival_time(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("Arrival time must be a valid ISO date and time.") from exc
    if result.tzinfo is not None:
        result = result.astimezone(timezone.utc).replace(tzinfo=None)
    return result


def format_time(value: datetime | None) -> str | None:
    return value.isoformat(timespec="seconds") if value else None


@dataclass
class Patient:
    patient_id: str
    arrival_time: datetime
    urgency: str
    resource_name: str
    sequence: int
    status: str = "waiting"
    allocated_at: datetime | None = None
    released_at: datetime | None = None


@dataclass
class Resource:
    name: str
    capacity: int
    used_seconds: float = 0.0
    allocations: set[str] = field(default_factory=set)


class HospitalSimulation:
    def __init__(self) -> None:
        self.patients: dict[str, Patient] = {}
        self.resources: dict[str, Resource] = {}
        self.sequence = 0
        self.lock = threading.RLock()
        self.set_resource("Bed", 2)

    def set_resource(self, name: str, capacity: int) -> None:
        name = name.strip()
        if not name:
            raise ValueError("Resource name is required.")
        if isinstance(capacity, bool) or not isinstance(capacity, int) or capacity < 0:
            raise ValueError("Capacity must be a whole number greater than or equal to zero.")
        existing_key = next(
            (key for key in self.resources if key.casefold() == name.casefold()), None
        )
        key = existing_key or name
        resource = self.resources.get(key)
        if resource and capacity < len(resource.allocations):
            raise ValueError("Capacity cannot be lower than the number of allocated patients.")
        if resource:
            resource.capacity = capacity
        else:
            self.resources[key] = Resource(name=key, capacity=capacity)
        self.dispatch_waiting()

    def add_patient(
        self, patient_id: str, arrival_time: str | None, urgency: str, resource_name: str
    ) -> Patient:
        patient_id = patient_id.strip()
        resource_name = resource_name.strip()
        if not patient_id:
            raise ValueError("Patient ID is required.")
        if patient_id in self.patients:
            raise KeyError("That patient ID is already registered.")
        if urgency not in URGENCY_RANK:
            raise ValueError("Invalid urgency category.")
        if not resource_name:
            raise ValueError("Required resource is required.")
        resource_key = next(
            (key for key in self.resources if key.casefold() == resource_name.casefold()),
            None,
        )
        if resource_key is None:
            raise ValueError("Add the required resource and capacity before registering patients.")

        patient = Patient(
            patient_id=patient_id,
            arrival_time=parse_arrival_time(arrival_time),
            urgency=urgency,
            resource_name=resource_key,
            sequence=self.sequence,
        )
        self.sequence += 1
        self.patients[patient_id] = patient
        self.dispatch_waiting()
        return patient

    def change_urgency(self, patient_id: str, urgency: str) -> None:
        patient = self.patients.get(patient_id)
        if patient is None:
            raise LookupError("Patient was not found.")
        if urgency not in URGENCY_RANK:
            raise ValueError("Invalid urgency category.")
        if patient.status == "released":
            raise ValueError("A released patient's urgency cannot be changed.")
        patient.urgency = urgency
        self.dispatch_waiting()

    def release_patient(self, patient_id: str) -> None:
        patient = self.patients.get(patient_id)
        if patient is None:
            raise LookupError("Patient was not found.")
        if patient.status != "allocated":
            raise ValueError("Only an allocated patient can be released.")
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        resource = self.resources[patient.resource_name]
        resource.allocations.remove(patient_id)
        if patient.allocated_at:
            resource.used_seconds += max(0.0, (now - patient.allocated_at).total_seconds())
        patient.status = "released"
        patient.released_at = now
        self.dispatch_waiting()

    def waiting_patients(self) -> list[Patient]:
        return sorted(
            (patient for patient in self.patients.values() if patient.status == "waiting"),
            key=lambda patient: (
                URGENCY_RANK[patient.urgency],
                patient.arrival_time,
                patient.sequence,
            ),
        )

    def dispatch_waiting(self) -> None:
        for patient in self.waiting_patients():
            resource = self.resources[patient.resource_name]
            if len(resource.allocations) >= resource.capacity:
                continue
            patient.status = "allocated"
            patient.allocated_at = datetime.now(timezone.utc).replace(tzinfo=None)
            resource.allocations.add(patient.patient_id)

    def state(self) -> dict[str, Any]:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        patients = sorted(
            self.patients.values(),
            key=lambda patient: (patient.arrival_time, patient.sequence),
        )
        resources = []
        total_capacity = 0
        total_in_use = 0
        for resource in sorted(self.resources.values(), key=lambda item: item.name.casefold()):
            in_use = len(resource.allocations)
            total_capacity += resource.capacity
            total_in_use += in_use
            elapsed = resource.used_seconds + sum(
                max(0.0, (now - self.patients[patient_id].allocated_at).total_seconds())
                for patient_id in resource.allocations
                if self.patients[patient_id].allocated_at
            )
            resources.append(
                {
                    "name": resource.name,
                    "capacity": resource.capacity,
                    "in_use": in_use,
                    "available": resource.capacity - in_use,
                    "utilization_percent": round(in_use / resource.capacity * 100, 1)
                    if resource.capacity
                    else 0,
                    "cumulative_patient_hours": round(elapsed / 3600, 3),
                }
            )

        return {
            "urgency_order": list(URGENCY_ORDER),
            "patients": [
                {
                    "id": patient.patient_id,
                    "arrival_time": format_time(patient.arrival_time),
                    "urgency": patient.urgency,
                    "resource": patient.resource_name,
                    "status": patient.status,
                    "allocated_at": format_time(patient.allocated_at),
                    "released_at": format_time(patient.released_at),
                }
                for patient in patients
            ],
            "waiting_order": [patient.patient_id for patient in self.waiting_patients()],
            "resources": resources,
            "totals": {
                "patients": len(patients),
                "waiting": sum(patient.status == "waiting" for patient in patients),
                "allocated": sum(patient.status == "allocated" for patient in patients),
                "released": sum(patient.status == "released" for patient in patients),
                "resource_capacity": total_capacity,
                "resources_in_use": total_in_use,
                "overall_utilization_percent": round(total_in_use / total_capacity * 100, 1)
                if total_capacity
                else 0,
            },
        }


SIMULATION = HospitalSimulation()

HTML_PAGE = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Patient Queue &amp; Resource POC</title>
  <style>
    :root { color-scheme: light; --ink:#192733; --muted:#60717d; --line:#dce4e8; --blue:#176b87; --pale:#edf6f8; --green:#23764b; --amber:#875900; --red:#a43434; }
    * { box-sizing:border-box; }
    body { margin:0; background:#f4f7f8; color:var(--ink); font:15px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif; }
    main { max-width:1100px; margin:32px auto; padding:0 20px 36px; }
    header { margin-bottom:22px; }
    h1 { margin:0 0 6px; font-size:clamp(1.6rem,4vw,2.2rem); }
    h2 { margin:0 0 14px; font-size:1.15rem; }
    p { margin:0; color:var(--muted); }
    .note { margin-top:10px; padding:10px 12px; background:var(--pale); border-left:3px solid var(--blue); border-radius:4px; }
    .grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(280px,1fr)); gap:16px; margin:18px 0; }
    .panel, .stat, .resource { background:#fff; border:1px solid var(--line); border-radius:9px; }
    .panel { padding:18px; }
    form { display:grid; gap:11px; }
    label { display:grid; gap:5px; font-weight:600; font-size:.9rem; }
    input, select, button { font:inherit; }
    input, select { width:100%; min-height:40px; padding:8px 10px; border:1px solid #bdcbd2; border-radius:5px; background:#fff; color:var(--ink); }
    button { min-height:38px; padding:7px 12px; border:0; border-radius:5px; background:var(--blue); color:white; font-weight:650; cursor:pointer; }
    button:hover { filter:brightness(.92); }
    button.secondary { background:#e9eff2; color:var(--ink); }
    button.danger { background:#a43434; }
    .stats { display:grid; grid-template-columns:repeat(auto-fit,minmax(140px,1fr)); gap:10px; margin:18px 0; }
    .stat { padding:13px 15px; }
    .stat strong { display:block; font-size:1.35rem; }
    .stat span { color:var(--muted); font-size:.88rem; }
    .resources { display:flex; flex-wrap:wrap; gap:10px; margin:0 0 18px; }
    .resource { min-width:190px; padding:12px 14px; }
    .resource strong { display:block; }
    .resource span { color:var(--muted); font-size:.88rem; }
    .section-head { display:flex; align-items:center; justify-content:space-between; gap:12px; margin:20px 0 10px; }
    .section-head h2 { margin:0; }
    .table-wrap { overflow-x:auto; background:#fff; border:1px solid var(--line); border-radius:8px; }
    table { border-collapse:collapse; width:100%; min-width:760px; }
    th, td { text-align:left; padding:11px 12px; border-bottom:1px solid var(--line); vertical-align:middle; }
    th { background:#f7fafb; color:#40515c; font-size:.84rem; }
    tr:last-child td { border-bottom:0; }
    .badge { display:inline-block; padding:3px 8px; border-radius:20px; font-size:.78rem; font-weight:700; }
    .status-allocated { background:#e5f4eb; color:var(--green); }
    .status-waiting { background:#fff3d8; color:var(--amber); }
    .status-released { background:#edf0f2; color:#586772; }
    .urgency { font-weight:700; }
    .row-action { display:flex; align-items:center; gap:6px; }
    .row-action select { min-width:115px; }
    .row-action button { white-space:nowrap; }
    #message { min-height:1.4em; margin:10px 0; font-weight:600; }
    #message.error { color:var(--red); }
    #message.success { color:var(--green); }
    .empty { color:var(--muted); text-align:center; padding:22px; }
    .foot { margin-top:16px; font-size:.85rem; }
    @media (max-width:560px) { main { margin-top:20px; padding:0 12px 24px; } .section-head { align-items:flex-start; flex-direction:column; } }
  </style>
</head>
<body>
<main>
  <header>
    <h1>Patient Queue &amp; Resource Allocation</h1>
    <p>Small, in-memory hospital simulation for a proof of concept.</p>
    <p class="note"><strong>Queue rule:</strong> Emergency → Urgent → Routine, then earliest arrival first. Equal arrival times use registration order. Changing an allocated patient's urgency does not preempt their resource; changes to waiting patients immediately reorder the queue.</p>
  </header>

  <div class="grid">
    <section class="panel">
      <h2>Register patient</h2>
      <form id="patient-form">
        <label>Patient ID <input name="id" required maxlength="80" autocomplete="off"></label>
        <label>Arrival time <input name="arrival_time" type="datetime-local" required></label>
        <label>Urgency
          <select name="urgency" required></select>
        </label>
        <label>Required resource
          <select name="resource" id="patient-resource" required></select>
        </label>
        <button type="submit">Register and allocate</button>
      </form>
    </section>
    <section class="panel">
      <h2>Set resource capacity</h2>
      <form id="resource-form">
        <label>Resource name <input name="name" required maxlength="60" placeholder="e.g. Bed" autocomplete="off"></label>
        <label>Total capacity <input name="capacity" type="number" min="0" step="1" value="2" required></label>
        <button type="submit">Save capacity</button>
      </form>
      <p class="foot">Use capacity 0 to temporarily make a resource unavailable. Capacity cannot be set below the number currently in use.</p>
    </section>
  </div>

  <div id="message" role="status" aria-live="polite"></div>
  <section aria-label="Simulation totals">
    <div id="stats" class="stats"></div>
    <div id="resources" class="resources"></div>
  </section>

  <div class="section-head">
    <h2>Patients</h2>
    <button id="export" class="secondary" type="button">Download CSV</button>
  </div>
  <div class="table-wrap">
    <table>
      <thead><tr><th>ID</th><th>Arrival</th><th>Urgency</th><th>Required resource</th><th>Status</th><th>Action</th></tr></thead>
      <tbody id="patients-body"></tbody>
    </table>
    <div id="empty" class="empty" hidden>No patients registered yet.</div>
  </div>
  <p class="foot">Data is held in memory and resets when the server restarts. CSV export contains the current patient list; the API uses JSON.</p>
</main>
<script>
  const $ = (selector) => document.querySelector(selector);
  let state;
  const escapeHtml = (value) => String(value).replace(/[&<>"']/g, (char) => ({
    "&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"
  }[char]));
  const readableTime = (value) => value ? new Date(value).toLocaleString() : "—";

  async function request(url, options = {}) {
    const response = await fetch(url, {
      ...options,
      headers: { "Content-Type":"application/json", ...(options.headers || {}) }
    });
    const body = await response.json();
    if (!response.ok) throw new Error(body.error || "Request failed.");
    return body;
  }

  function showMessage(text, isError = false) {
    const node = $("#message");
    node.textContent = text;
    node.className = isError ? "error" : "success";
  }

  function setSelectOptions(select, values, selected) {
    const oldValue = selected || select.value;
    select.replaceChildren(...values.map((value) => {
      const option = document.createElement("option");
      option.value = value;
      option.textContent = value;
      return option;
    }));
    if (values.includes(oldValue)) select.value = oldValue;
  }

  function render() {
    const totals = state.totals;
    const stats = [
      ["Patients", totals.patients], ["Waiting", totals.waiting],
      ["Allocated", totals.allocated], ["Released", totals.released],
      ["Overall resource use", `${totals.overall_utilization_percent}%`]
    ];
    $("#stats").replaceChildren(...stats.map(([label, value]) => {
      const card = document.createElement("div");
      card.className = "stat";
      const number = document.createElement("strong");
      number.textContent = value;
      const caption = document.createElement("span");
      caption.textContent = label;
      card.append(number, caption);
      return card;
    }));

    $("#resources").replaceChildren(...state.resources.map((resource) => {
      const card = document.createElement("div");
      card.className = "resource";
      const title = document.createElement("strong");
      title.textContent = resource.name;
      const details = document.createElement("span");
      details.textContent = `${resource.in_use}/${resource.capacity} in use · ${resource.utilization_percent}% current use · ${resource.cumulative_patient_hours} patient-hours`;
      card.append(title, details);
      return card;
    }));

    setSelectOptions($('select[name="urgency"]'), state.urgency_order);
    setSelectOptions($("#patient-resource"), state.resources.map((item) => item.name));
    const rows = state.patients.map((patient) => {
      const row = document.createElement("tr");
      const urgencyOptions = state.urgency_order.map((category) =>
        `<option value="${escapeHtml(category)}"${patient.urgency === category ? " selected" : ""}>${escapeHtml(category)}</option>`
      ).join("");
      let action = "—";
      if (patient.status === "allocated") {
        action = `<button class="danger" data-release="${escapeHtml(patient.id)}" type="button">Release</button>`;
      } else if (patient.status === "waiting") {
        action = `<div class="row-action"><select aria-label="New urgency for ${escapeHtml(patient.id)}" data-urgency="${escapeHtml(patient.id)}">${urgencyOptions}</select><button class="secondary" data-update="${escapeHtml(patient.id)}" type="button">Update</button></div>`;
      }
      row.innerHTML = `
        <td>${escapeHtml(patient.id)}</td>
        <td>${escapeHtml(readableTime(patient.arrival_time))}</td>
        <td class="urgency">${escapeHtml(patient.urgency)}</td>
        <td>${escapeHtml(patient.resource)}</td>
        <td><span class="badge status-${escapeHtml(patient.status)}">${escapeHtml(patient.status)}</span></td>
        <td>${action}</td>`;
      return row;
    });
    $("#patients-body").replaceChildren(...rows);
    $("#empty").hidden = state.patients.length > 0;
  }

  async function refresh() {
    state = await request("/api/state");
    render();
  }

  $("#patient-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(event.currentTarget));
    try {
      await request("/api/patients", { method:"POST", body:JSON.stringify(values) });
      event.currentTarget.reset();
      event.currentTarget.elements.arrival_time.value = new Date(Date.now() - new Date().getTimezoneOffset() * 60000).toISOString().slice(0, 16);
      showMessage("Patient registered.");
      await refresh();
    } catch (error) { showMessage(error.message, true); }
  });

  $("#resource-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const values = Object.fromEntries(new FormData(event.currentTarget));
    values.capacity = Number(values.capacity);
    try {
      await request("/api/resources", { method:"POST", body:JSON.stringify(values) });
      showMessage("Resource capacity saved; eligible waiting patients were reconsidered.");
      await refresh();
    } catch (error) { showMessage(error.message, true); }
  });

  $("#patients-body").addEventListener("click", async (event) => {
    const releaseId = event.target.dataset.release;
    const updateId = event.target.dataset.update;
    try {
      if (releaseId) {
        await request(`/api/patients/${encodeURIComponent(releaseId)}/release`, { method:"POST", body:"{}" });
        showMessage(`Released ${releaseId}; waiting patients were reconsidered.`);
      } else if (updateId) {
        const urgency = $(`[data-urgency="${CSS.escape(updateId)}"]`).value;
        await request(`/api/patients/${encodeURIComponent(updateId)}/urgency`, {
          method:"POST", body:JSON.stringify({ urgency })
        });
        showMessage(`Urgency updated for ${updateId}.`);
      } else return;
      await refresh();
    } catch (error) { showMessage(error.message, true); }
  });

  $("#export").addEventListener("click", () => { window.location.href = "/api/export.csv"; });

  const initialArrival = new Date(Date.now() - new Date().getTimezoneOffset() * 60000).toISOString().slice(0, 16);
  $('input[name="arrival_time"]').value = initialArrival;
  refresh().catch((error) => showMessage(error.message, true));
</script>
</body>
</html>
"""


class RequestHandler(BaseHTTPRequestHandler):
    def send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 1_000_000:
                raise ValueError("Request body must be between 1 byte and 1 MB.")
            payload = json.loads(self.rfile.read(length))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError("Request body must contain valid JSON.") from exc
        if not isinstance(payload, dict):
            raise ValueError("Request body must be a JSON object.")
        return payload

    def do_GET(self) -> None:
        if self.path == "/":
            body = HTML_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/api/state":
            with SIMULATION.lock:
                self.send_json(200, SIMULATION.state())
            return
        if self.path == "/api/export.csv":
            with SIMULATION.lock:
                output = io.StringIO(newline="")
                writer = csv.writer(output)
                writer.writerow(("id", "arrival_time", "urgency", "resource", "status"))
                for patient in sorted(
                    SIMULATION.patients.values(),
                    key=lambda item: (item.arrival_time, item.sequence),
                ):
                    writer.writerow(
                        (
                            patient.patient_id,
                            format_time(patient.arrival_time),
                            patient.urgency,
                            patient.resource_name,
                            patient.status,
                        )
                    )
            body = output.getvalue().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/csv; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="patients.csv"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_json(404, {"error": "Endpoint not found."})

    def do_POST(self) -> None:
        try:
            payload = self.read_json()
            with SIMULATION.lock:
                if self.path == "/api/patients":
                    SIMULATION.add_patient(
                        str(payload.get("id", "")),
                        str(payload.get("arrival_time", "")),
                        str(payload.get("urgency", "")),
                        str(payload.get("resource", "")),
                    )
                elif self.path == "/api/resources":
                    SIMULATION.set_resource(
                        str(payload.get("name", "")), payload.get("capacity")
                    )
                elif self.path.startswith("/api/patients/"):
                    parts = self.path.strip("/").split("/")
                    if len(parts) != 4:
                        self.send_json(404, {"error": "Endpoint not found."})
                        return
                    patient_id = unquote(parts[2])
                    if parts[3] == "urgency":
                        SIMULATION.change_urgency(patient_id, str(payload.get("urgency", "")))
                    elif parts[3] == "release":
                        SIMULATION.release_patient(patient_id)
                    else:
                        self.send_json(404, {"error": "Endpoint not found."})
                        return
                else:
                    self.send_json(404, {"error": "Endpoint not found."})
                    return
                self.send_json(200, SIMULATION.state())
        except KeyError as exc:
            self.send_json(409, {"error": str(exc).strip("'")})
        except LookupError as exc:
            self.send_json(404, {"error": str(exc)})
        except (ValueError, TypeError) as exc:
            self.send_json(400, {"error": str(exc)})

    def log_message(self, format: str, *args: Any) -> None:
        print("%s - %s" % (self.address_string(), format % args))


def main() -> None:
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    server = ThreadingHTTPServer((host, port), RequestHandler)
    print(f"Patient queue POC available at http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
