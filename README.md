# Gothenburg Traffic Simulation

An interactive model of central Gothenburg, developed as a Chalmers student
project using traffic counts supplied by Göteborgs Stad. Explore measured 2025
traffic, a 2027 forecast, and saved SUMO scenarios on the map. Run date
simulations, road closure analyses and traffic stress tests on your own computer.

[Open the map](https://gust050.github.io/gothenburg-traffic-sim/) ·
[Get started](#get-started) · [Architecture](ARCHITECTURE.md)

> **Online preview:** GitHub Pages serves the map and saved results. It cannot
> run Python, SUMO, or a new simulation. The app marks those actions as local.

## Main workflows

| Local app | What you can do |
| --- | --- |
| **Simulera datum** | Build and inspect traffic for a chosen date or up to seven consecutive days. |
| **Vägavstängning** | Select roads and analyse a closure window or a multi-day work period. Candidate costs are screened before selected SUMO checks; results remain provisional decision support. |
| **Stresstesta trafik** | Create vehicle groups and driver programs, schedule incidents, and change the scenario while a microscopic SUMO run is active. |

The map also plays historical and forecast traffic. Its road-colour support
index describes proximity to sensors and, for scenarios, variation across runs.
It is **not** a probability that the predicted traffic is correct.

![Measured traffic at six sensors over a typical day, vehicles per 15 minutes](plots/daily_profile.png)

*Measured source data, not a simulation result or an app screenshot.*

<details>
<summary>View missing observations by month and sensor</summary>

![Missing observations by month and sensor in 2025](plots/missing_heatmap.png)

*Missing observations remain missing in validation; they are not filled with
simulated traffic.*

</details>

## Get started

**View existing results:** [open the hosted map](https://gust050.github.io/gothenburg-traffic-sim/).
No installation is needed for the preview. On macOS or Linux, a local copy of
the same viewer can also start with Python's standard library:

```bash
git clone https://github.com/GUST050/gothenburg-traffic-sim.git
cd gothenburg-traffic-sim
python3 serve.py
```

Open the address printed by the server and keep that terminal open. On macOS,
`start.command` is a Finder shortcut for this viewer. The viewer can show the
tracked map and saved scenarios without installing the simulation packages.

**Run new simulations:** use a macOS or Linux environment with Python 3.11 or
3.12, Git, enough disk space for generated data, and access to the project's
input data. From the repository root:

```bash
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python build_sumo_net.py
python -m dirsplit.predict
python serve.py
```

If your installed supported version is Python 3.11, use `python3.11` in the
first command. Check `python --version` after activation before installing.

`requirements.txt` installs the scientific Python packages and declares
`eclipse-sumo`. Set `SUMO_HOME` to select an existing SUMO installation. The
network and direction-split steps are required on a fresh clone because their
outputs under `sumo/` are generated locally and are not stored in Git. The
first date or closure simulation may also need to fetch source data and build
a candidate route pool. In the app, use **Simulera datum**, **Vägavstängning**
or **Stresstesta trafik**. Runtime depends on the scenario and available
cached demand.

<details>
<summary>Windows setup (optional, via WSL)</summary>

Install [Ubuntu 24.04 in WSL](https://documentation.ubuntu.com/wsl/latest/guides/install-ubuntu-wsl2/)
from an administrator PowerShell, then restart Windows if prompted and create
your Ubuntu user:

```powershell
wsl --install -d Ubuntu-24.04
```

In the Ubuntu terminal, clone into your Linux home directory and use the
optional launcher. It prepares a local virtual environment, SUMO network and
direction split on the first run; later runs reuse them:

```bash
sudo apt update && sudo apt install -y git python3 python3-venv
git clone https://github.com/GUST050/gothenburg-traffic-sim.git ~/gothenburg-traffic-sim
cd ~/gothenburg-traffic-sim
./start-wsl.sh
```

Open the printed `http://localhost:PORT` address in your Windows browser and
keep Ubuntu open while using **Simulera datum** or **Vägavstängning**. Stop with
Ctrl+C. For later starts, run `cd ~/gothenburg-traffic-sim && ./start-wsl.sh`
in Ubuntu. [Microsoft documents Windows-to-WSL localhost access](https://learn.microsoft.com/en-us/windows/wsl/networking)
and [recommends storing Linux projects in the WSL filesystem](https://learn.microsoft.com/en-us/windows/wsl/filesystems).
This route is prepared in the repository but has not yet been tested on a
Windows machine.

The launcher caps interactive worker processes to the logical CPUs actually
available inside WSL. PFE calibration uses that cap; scenario checks use at
most three workers, and independent daily closure search at most eight. WSL
normally gets all Windows logical CPUs but [defaults to half the host RAM](https://learn.microsoft.com/en-us/windows/wsl/wsl-config),
so a large analysis can still run out of memory on another computer. The
worker cap changes parallelism, not the simulation or validation rules.

</details>

<details>
<summary>Docker setup (any OS with Docker)</summary>

On Windows, start Docker Desktop and double-click [`start.cmd`](start.cmd).
When the server is ready, open [localhost:8000](http://localhost:8000) and
select **Stresstesta trafik**. Leave the launch window open and use Ctrl+C to
stop the server. The launcher reuses existing containers and their saved runs.

The image installs `requirements.txt` (SUMO comes from the `eclipse-sumo`
wheel) and builds the SUMO network and direction split, so no local Python is
needed:

```bash
docker compose up --build
```

or, without Compose:

```bash
docker build -t gothenburg-traffic-sim .
docker run --rm -p 127.0.0.1:8000:8000 gothenburg-traffic-sim
```

Open `http://localhost:8000`. Publish the port on `127.0.0.1` only, as above:
the scenario API has no authentication. Inside the container the server binds
all interfaces because `TRAFFIC_SIM_BIND_HOST=0.0.0.0` is set in the image;
without that variable `serve.py` stays on loopback. If Docker has fewer CPUs
than the host reports, set `TRAFFIC_SIM_INTERACTIVE_WORKER_CAP`.

Generated demand, runs and published scenarios live in the container, so they
survive `docker compose stop`/`start` but are reset by `docker compose down`
or a new `docker run --rm`. The image is about 2.5 GB. The first simulation
may fetch source data from the internet, as it does without Docker.

</details>

| Environment | Current support |
| --- | --- |
| Hosted map | Browser-only preview. Checked in the project browser; other browsers and devices have not all been tested. |
| macOS | Local viewer and simulation workflows have been exercised here. `start.command` is macOS-only. |
| Linux | CI runs lint and tests on Ubuntu with Python 3.11 and 3.12. Full interactive SUMO workflows have not been verified on every Linux setup. |
| Windows via WSL | Optional Ubuntu launcher included; Windows browser can use the WSL localhost server. Full date and closure workflows still need testing on Windows hardware. |
| Docker | Image built and exercised on Docker 29 in WSL: the map, one date recalibration and one closure ran end to end, and the test suite ran inside the image. A Windows (CRLF) checkout is normalised to the repository's LF bytes during the build. Compose itself was not run. |
| Native Windows | Local server and simulation are not supported: the code uses POSIX file locks, process groups, and fork workers. The hosted map remains available in a browser. |

## Stress-test traffic

Start the local app with a built SUMO network and open **Stresstesta trafik**.
Choose start and destination roads on the map or enter their directed road IDs.
Add one vehicle or a group, set its first departure and interval in simulation
seconds, and pick a driving style. An interval of zero requests a burst.
The default budget is 100,000 custom vehicles per run. Set
`TRAFFIC_SIM_STRESS_VEHICLE_BUDGET` on the local server to change it.

The network starts empty by default. To include background traffic, first
build local demand with **Simulera datum**, then select the saved q50 build and
choose a window within its displayed time range. The workspace verifies that
the route file and network match that build.

Add roadblocks and lane accidents before starting, or inject them during a
run. A roadblock closes the selected direction. An accident closes the chosen
lanes on that directed road. Pause to make changes at a specific simulation
second, advance one second with **Stega 1 s**, or resume at 1×, 5×, or 20×.
A repeatable example is to schedule a group, start paused, step once, add an
accident and resume.

Save named driver programs before starting and assign them to scheduled or
live groups. Programs extend the selected driving style with short rules.

```text
on start -> speed 0.9
on blocked -> reroute
on queued 15 -> speed 0.7
on clear -> reset_speed
```

`queued` measures continuous time standing still in the network. The
`wait` action tells a blocked driver to keep its route until the blockage
clears. `speed` sets a factor between 0.25 and 1.30 and `reset_speed`
restores the group's style. SUMO handles the vehicle's motion.

The workspace shows aggregate, group and style outcomes, including the cars
still waiting to enter and the peak number standing still on the road.
Download completed results as JSON. Use **Spela om**, or open a previous
stress test from **Körhistorik**, to replay the same inputs and effective
live changes with the saved SUMO version. Run files are under `runs/stress/`.
Treat the results as diagnostic scenario experiments on the modeled network.

## Scope and evidence

The model covers the inner city, with six traffic sensors as direct constraints.
Direction splits and origin–destination flows away from those sensors are
estimates. Held-out station validation does not meet the project's guideline,
so simulated traffic and closure results should be treated as provisional.
The [improvement plan](IMPROVEMENT_PLAN.md) records the validation boundary and
current work; [architecture](ARCHITECTURE.md) explains the data, demand,
simulation, and evidence contracts.

| More detail | Where to look |
| --- | --- |
| Sensor inputs and adding data | [Data guide](data_in/README.md) |
| Code structure and model contracts | [Architecture](ARCHITECTURE.md) |
| Validation, limitations, and priorities | [Improvement plan](IMPROVEMENT_PLAN.md) |
| Tests and contribution conventions | [Agent guide](AGENTS.md) |

Run `python -m pytest -q tests` in the installed environment for the Python
suite. [GitHub Actions](.github/workflows/ci.yml) runs Ubuntu checks, but the
full clean-clone suite currently fails, including tests that require generated
or archived SUMO artifacts. A green cross-platform release gate is not yet in place.
