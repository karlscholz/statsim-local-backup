
> **Important for go-around and diversion detection!!!**
>
> Download `airports.csv` from:
>
> https://davidmegginson.github.io/ourairports-data/airports.csv
>
> Put `airports.csv` inside the VATSIM ID folder alongside the flight JSON files, then drop it into the bulk viewer together with the JSON files.


# StatSim Offline Backup & Viewer

Statsim only shows your flight data online for a limited time. This will help you keep a local backup of your flight data and analyze it later, even after StatSim has archived it.

Just run this manually after a flight. It is not designed to be run periodically, I'm not affiliated with StatSim, but please do not spam StatSim's API.

![bulk-viewer](bulk-viewer.png)
## Files

- `statsim_backup.py` — syncs new flights from StatSim to your local drive as one JSON file per flight.
- `statsim_bulk_stats_viewer.html` — drag/drop **MANY** JSON files to analyze all flights.
- `statsim_single_flight_viewer.html` — drag/drop **ONE** JSON file to inspect one flight (inspired by the online statsim viewer)

## Getting started

1. Copy `env.sample` to `.env`.
2. Edit `.env` and set:
   - `BACKUP_ROOT` to the location of where you want to store your flight data
   - `VATSIM_IDS` to a comma-separated list of your VATSIM IDs (e.g. `123456,654321`)
   - `STATSIM_API_KEY` to your StatSim API key (you can get one from https://statsim.net/about)
3. Run the backup manually after a flight:

```bash
python statsim_backup.py
```

No extra Python packages are required, just download standard Python.


Feel free to reach out to me via the email in my GitHub profile if you have any questions, bugs or suggestions!
