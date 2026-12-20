# Saudia flight searches

Configure searches in `target.py` under `SEARCHES`. Each entry has `origin`,
`destination`, and `departure` (a `date`); add `return_date` for a round trip.
Set `to_region` when the destination region differs from `KSA`; for example,
the AHB to CAI search uses `Africa`. Optional search parameters include
`region`, `from_region`, `to_region`, `passenger_count`, `currency`,
`language`, `point_of_sale`, `guest_office_id`, and `api_language`; omitted
parameters retain the default KSA/SAR/English request settings.
Add as many entries as needed: all searches run concurrently, each in its own
tab. Set `MAX_TABS_PER_WINDOW` in the same file to control the tab limit
(default: 3). Additional windows are created automatically.

On Windows, install the packages in `requirements.txt`, install Chrome at the
path configured in `browser.py`, and configure `PROXY_HOST`, `PROXY_PORT`,
`PROXY_USERNAME`, and `PROXY_PASSWORD` in `.env`. Run:

```
python main.py
```

Each run saves separate files under
`data/<UTC run timestamp>/<search number>_<origin>_<destination>/`:
`tokens.json`, `saudia_raw_response.json`, and `processed_flights.json`.
For a round trip, one request contains both itineraries and produces one raw
and one processed file. The response is processed as returned by the airline;
it is not necessarily a combined round-trip fare. In the tested AHB to CAI
search, the response contained outbound journeys only; return journeys are not
retrieved separately.
These files are ignored by Git. Tokens are sensitive; do not share them.
If a request fails, its raw JSON response is saved when available and the run
exits with an error after the other searches finish. Chrome is closed after
the run.
