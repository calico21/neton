# Neton Source Probe Report

- **Generated (UTC):** `2026-12-27T21:08:46.465693+00:00`
- **Total Sources Probed:** `53`
- **Status Counts:** `AUTH_GATED=13`, `LIVE_OK=38`, `MAINTENANCE=1`, `SUNSET=1`

| # | source_id | domain | status | HTTP | latency_ms | license | NC | lag_s | auth_env_vars | probe_url | sample_schema |
| - | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `open_waters_ais` | maritime | **LIVE_OK** | 101 | 379 | `ODbL-1.0/CC-BY-4.0/NLOD-2.0` | no | 60 | `OPEN_WATERS_AIS_TOKEN` | `wss://ais.openwaters.io/v1/stream` | `ws_open subproto=None` |
| 2 | `digitraffic_ais` | maritime | **LIVE_OK** | 200 | 311 | `CC-BY-4.0` | no | 60 | `none` | `https://meri.digitraffic.fi/api/ais/v1/locations` | `text head='{'` |
| 3 | `barentswatch_ais` | maritime | **AUTH_GATED** | — | — | `NLOD-2.0` | no | 60 | `BARENTSWATCH_CLIENT_ID,BARENTSWATCH_CLIENT_SECRET` | `https://id.barentswatch.no/connect/token` | `needs BARENTSWATCH_CLIENT_ID,BARENTSWATCH_CLIENT_SECRET` |
| 4 | `gfw` | maritime | **AUTH_GATED** | — | — | `CC-BY-NC-4.0` | YES | 259200 | `GFW_API_TOKEN` | `https://gateway.api.globalfishingwatch.org/v3/vessels/search` | `needs GFW_API_TOKEN` |
| 5 | `imf_portwatch` | maritime | **LIVE_OK** | 200 | 289 | `CC-BY-4.0` | no | 86400 | `none` | `https://services9.arcgis.com/weJ1QsnbMYJlCHdG/arcgis/rest/services/Dai` | `json_obj keys=['currentVersion', 'id', 'name', 'type', 'serviceItemId', ` |
| 6 | `emodnet` | maritime | **LIVE_OK** | 200 | 635 | `CC-BY-4.0` | no | 2592000 | `none` | `https://ows.emodnet-humanactivities.eu/wms?service=WMS&request=GetCapa` | `xml/html bytes=196608 head='<?xml version="1.0" encoding="UTF-8"?><WMS_C` |
| 7 | `ais_stream` | maritime | **SUNSET** | — | — | `Proprietary-Free` | no | 5 | `AISSTREAM_API_KEY` | `wss://stream.aisstream.io/v0/stream` | `deprecated` |
| 8 | `adsb_lol` | aviation | **LIVE_OK** | 200 | 293 | `ODbL-1.0` | no | 5 | `ADSB_LOL_KEY` | `https://api.adsb.lol/v2/mil` | `json_obj keys=['ac', 'msg', 'now', 'total', 'ctime', 'ptime']` |
| 9 | `avio_adsb` | aviation | **LIVE_OK** | 200 | 485 | `CC-BY-NC-4.0` | YES | 15 | `AVIOADSB_KEY` | `https://avioadsb.org/v1/acars` | `json_obj keys=['messages', 'msg', 'now', 'total', 'latest', 'ctime', 'pt` |
| 10 | `adsb_fi` | aviation | **MAINTENANCE** | 503 | 335 | `CC-BY-NC-4.0` | YES | 5 | `none` | `https://opendata.adsb.fi/api/v3/lat/36.0/lon/-5.5/dist/250` | `empty` |
| 11 | `airplanes_live` | aviation | **AUTH_GATED** | 403 | 286 | `Custom-Restricted` | YES | 5 | `AIRPLANES_LIVE_TOKEN` | `https://api.airplanes.live/v2/mil` | `json_obj keys=['message']` |
| 12 | `opensky_adsb` | aviation | **LIVE_OK** | 200 | 263 | `OpenSky-NonCommercial` | YES | 15 | `OPENSKY_CLIENT_ID,OPENSKY_CLIENT_SECRET` | `https://opensky-network.org/api/states/all?lamin=35.4&lomin=-6.4&lamax` | `json_obj keys=['time', 'states']` |
| 13 | `gpsjam` | aviation | **LIVE_OK** | 200 | 358 | `CC-BY-4.0` | no | 86400 | `none` | `https://gpsjam.org/data/manifest.csv` | `text head='date,suspect,num_bad_aircraft_hexes,source'` |
| 14 | `celestrak_tle` | space | **LIVE_OK** | 200 | 1077 | `Public-Domain` | no | 21600 | `none` | `https://celestrak.org/NORAD/elements/gp.php?NAME=ISS&FORMAT=tle` | `text head='UME (ISS)               '` |
| 15 | `satnogs` | space | **LIVE_OK** | 200 | 968 | `CC-BY-SA-4.0` | no | 86400 | `none` | `https://db.satnogs.org/api/satellites/?format=json&norad_cat_id=25544` | `json_arr len=1 item=['sat_id', 'norad_cat_id', 'norad_follow_id', 'name'` |
| 16 | `cdse_sar` | space | **LIVE_OK** | 200 | 514 | `CC-BY-4.0/EU-Copernicus` | no | 7200 | `CDSE_USERNAME,CDSE_PASSWORD` | `https://stac.dataspace.copernicus.eu/v1/collections/sentinel-1-grd` | `json_obj keys=['id', 'type', 'links', 'title', 'assets', 'extent', 'lice` |
| 17 | `noaa_swpc` | space | **LIVE_OK** | 200 | 121 | `Public-Domain-USGov` | no | 900 | `none` | `https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json` | `json_arr len=63 item=['time_tag', 'Kp', 'a_running', 'station_count']` |
| 18 | `nasa_firms` | earth | **AUTH_GATED** | — | — | `Public-Domain-USGov` | no | 10800 | `FIRMS_MAP_KEY` | `https://firms.modaps.eosdis.nasa.gov/api/area/csv` | `needs FIRMS_MAP_KEY` |
| 19 | `open_meteo` | earth | **LIVE_OK** | 200 | 308 | `CC-BY-4.0-NC` | YES | 3600 | `none` | `https://api.open-meteo.com/v1/forecast?latitude=36.0&longitude=-5.5&cu` | `json_obj keys=['latitude', 'longitude', 'generationtime_ms', 'utc_offset` |
| 20 | `noaa_gfs` | earth | **LIVE_OK** | 200 | 425 | `Public-Domain-USGov` | no | 14400 | `none` | `https://noaa-gfs-bdp-pds.s3.amazonaws.com/?list-type=2&prefix=gfs.&del` | `xml/html bytes=690 head='<?xml version="1.0" encoding="UTF-8"?>\n<ListB'` |
| 21 | `rainviewer` | earth | **LIVE_OK** | 200 | 237 | `RainViewer-Free-API` | YES | 600 | `none` | `https://api.rainviewer.com/public/weather-maps.json` | `json_obj keys=['version', 'generated', 'host', 'radar', 'satellite']` |
| 22 | `ign_eq` | earth | **LIVE_OK** | 200 | 160 | `CC-BY-4.0` | no | 600 | `none` | `https://www.ign.es/ign/RssTools/sismologia.xml` | `xml/html bytes=12757 head='<?xml version="1.0" encoding="UTF-8"?>\r\n<rs` |
| 23 | `gdacs` | earth | **LIVE_OK** | 200 | 690 | `GDACS-Open` | no | 1800 | `none` | `https://www.gdacs.org/xml/rss.xml` | `xml/html bytes=196608 head='\ufeff<?xml version="1.0" encoding="utf-8"?>` |
| 24 | `nasa_eonet` | earth | **LIVE_OK** | 200 | 1075 | `Public-Domain-USGov` | no | 3600 | `none` | `https://eonet.gsfc.nasa.gov/api/v3/events?status=open&limit=5` | `json_obj keys=['title', 'description', 'link', 'events']` |
| 25 | `nws_alerts` | earth | **LIVE_OK** | 200 | 1562 | `Public-Domain-USGov` | no | 300 | `none` | `https://api.weather.gov/alerts/active?status=actual&severity=Extreme,S` | `text head='{'` |
| 26 | `openaq` | earth | **AUTH_GATED** | 401 | 138 | `OpenAQ-Open` | no | 3600 | `OPENAQ_API_KEY` | `https://api.openaq.org/v3/locations?limit=1` | `json_obj keys=['message']` |
| 27 | `safecast` | earth | **LIVE_OK** | 200 | 1855 | `CC0-1.0` | no | 86400 | `none` | `https://api.safecast.org/measurements.json?per_page=1` | `json_arr len=1 item=['id', 'user_id', 'value', 'unit', 'location_name', ` |
| 28 | `openzenith` | earth | **LIVE_OK** | 200 | 215 | `MIT` | no | 604800 | `none` | `https://huggingface.co/api/datasets?search=openzenith&limit=3` | `json_arr len=2 item=['_id', 'id', 'author', 'disabled', 'gated', 'lastMo` |
| 29 | `osm_dense` | infra | **LIVE_OK** | 200 | 294 | `ODbL-1.0` | no | 86400 | `none` | `https://overpass-api.de/api/status` | `text head='Connected as: 0'` |
| 30 | `telegeography` | infra | **LIVE_OK** | 200 | 929 | `CC-BY-NC-SA-4.0` | YES | 604800 | `none` | `https://www.submarinecablemap.com/api/v3/cable/cable-geo.json` | `text head='{"type":"FeatureCollection","name":"submarine_cables","crs":'` |
| 31 | `gem_energy` | infra | **LIVE_OK** | 200 | 1395 | `CC-BY-4.0` | no | 2592000 | `none` | `https://globalenergymonitor.org/projects/global-gas-infrastructure-tra` | `xml/html bytes=115522 head='<!DOCTYPE html>\n<html lang="en" dir="ltr" p` |
| 32 | `entsoe` | infra | **AUTH_GATED** | — | — | `ENTSOE-Terms-Restricted` | YES | 3600 | `ENTSOE_API_TOKEN` | `https://web-api.tp.entsoe.eu/api` | `needs ENTSOE_API_TOKEN` |
| 33 | `gie_agsi_alsi` | infra | **AUTH_GATED** | — | — | `GIE-Terms` | no | 172800 | `GIE_API_KEY` | `https://agsi.gie.eu/api` | `needs GIE_API_KEY` |
| 34 | `ree` | infra | **LIVE_OK** | 200 | 268 | `CC-BY-4.0` | no | 3600 | `none` | `https://apidatos.ree.es/en/datos/generacion/estructura-generacion?star` | `json_obj keys=['data', 'included']` |
| 35 | `elexon_bmrs` | infra | **LIVE_OK** | 200 | 298 | `OGL-UK-3.0` | no | 1800 | `none` | `https://data.elexon.co.uk/bmrs/api/v1/generation/outturn/summary?inclu` | `json_arr len=47 item=['startTime', 'settlementPeriod', 'data']` |
| 36 | `entsog` | infra | **LIVE_OK** | 200 | 352 | `CC-BY-4.0` | no | 7200 | `none` | `https://transparency.entsog.eu/api/v1/operationalData?limit=2&indicato` | `json_obj keys=['meta', 'operationalData']` |
| 37 | `public_cams` | infra | **LIVE_OK** | 200 | 242 | `OGL-UK/CC-BY-4.0` | no | 300 | `none` | `https://api.tfl.gov.uk/Place/Type/JamCam` | `text head='[{"$type":"Tfl.Api.Presentation.Entities.Place, Tfl.Api.Pres'` |
| 38 | `kiwisdr` | infra | **LIVE_OK** | 200 | 298 | `Public-Directory` | no | 86400 | `none` | `https://cdn.aethersdr.com/kiwi.json` | `text head='{"schema":1,"source":"https://files.kiwisdr.com/public/","fe'` |
| 39 | `gdelt_events` | geopolitics | **LIVE_OK** | 200 | 331 | `GDELT-Open` | no | 900 | `none` | `https://data.gdeltproject.org/gdeltv2/lastupdate.txt` | `text head='45057 11766f6aecfe25aefbce9aa6a5d456ba http://data.gdeltproj'` |
| 40 | `opensanctions` | geopolitics | **LIVE_OK** | 200 | 457 | `CC-BY-NC-4.0` | YES | 86400 | `none` | `https://data.opensanctions.org/datasets/latest/us_ofac_sdn/targets.sim` | `text head='"id","schema","name","aliases","birth_date","countries","add'` |
| 41 | `acled` | geopolitics | **AUTH_GATED** | — | — | `ACLED-NC-NoRedist` | YES | 604800 | `ACLED_EMAIL,ACLED_PASSWORD` | `https://acleddata.com/oauth/token` | `needs ACLED_EMAIL,ACLED_PASSWORD` |
| 42 | `ucdp` | geopolitics | **AUTH_GATED** | 401 | 704 | `CC-BY-4.0` | no | 2592000 | `UCDP_ACCESS_TOKEN` | `https://ucdpapi.pcr.uu.se/api/gedevents/26.1?pagesize=1` | `text head='API token required. Add header: x-ucdp-access-token: <your-t'` |
| 43 | `reliefweb` | geopolitics | **AUTH_GATED** | 403 | 503 | `CC-BY-4.0` | no | 3600 | `RELIEFWEB_APPNAME` | `https://api.reliefweb.int/v2/reports?appname=neton-geo-monitor&limit=3` | `json_obj keys=['status', 'time', 'error']` |
| 44 | `deepstate` | geopolitics | **LIVE_OK** | 200 | 347 | `Custom-Check-ToS` | YES | 3600 | `none` | `https://deepstatemap.live/api/history/last` | `text head='{"id":1798405417,"map":{"type":"FeatureCollection","features'` |
| 45 | `cloudflare_radar` | cyber | **AUTH_GATED** | — | — | `CC-BY-NC-4.0` | YES | 300 | `CLOUDFLARE_RADAR_TOKEN` | `https://api.cloudflare.com/client/v4/radar/annotations/outages?limit=1` | `needs CLOUDFLARE_RADAR_TOKEN` |
| 46 | `cisa_kev` | cyber | **LIVE_OK** | 200 | 188 | `Public-Domain-USGov` | no | 3600 | `none` | `https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnera` | `text head='{'` |
| 47 | `ioda_ripestat` | cyber | **LIVE_OK** | 200 | 419 | `CC-BY-4.0` | no | 900 | `none` | `https://stat.ripe.net/data/country-routing-stats/data.json?resource=ES` | `text head='{"messages":[],"see_also":[],"version":"0.2","data_call_name'` |
| 48 | `abuse_ch` | cyber | **AUTH_GATED** | — | — | `CC0-NonProfit-Key` | YES | 3600 | `ABUSECH_AUTH_KEY` | `https://threatfox-api.abuse.ch/api/v1/` | `needs ABUSECH_AUTH_KEY` |
| 49 | `sec_edgar` | macro | **LIVE_OK** | 200 | 217 | `Public-Domain-USGov` | no | 300 | `none` | `https://www.sec.gov/files/company_tickers.json` | `text head='{"0":{"cik_str":320193,"ticker":"AAPL","title":"Apple Inc."}'` |
| 50 | `gleif` | macro | **LIVE_OK** | 200 | 537 | `CC0-1.0` | no | 86400 | `none` | `https://api.gleif.org/api/v1/lei-records?page[size]=1` | `json_obj keys=['meta', 'links', 'data']` |
| 51 | `fred_alfred` | macro | **AUTH_GATED** | — | — | `Public-Domain-Mixed` | no | 86400 | `FRED_API_KEY` | `https://api.stlouisfed.org/fred/series/observations` | `needs FRED_API_KEY` |
| 52 | `cftc_cot` | macro | **LIVE_OK** | 200 | 947 | `Public-Domain-USGov` | no | 259200 | `none` | `https://publicreporting.cftc.gov/resource/6dca-aqww.json?$limit=2` | `json_arr len=2 item=['id', 'market_and_exchange_names', 'report_date_as_` |
| 53 | `market_eod` | macro | **LIVE_OK** | 200 | 232 | `Public-EOD-Delayed` | YES | 86400 | `none` | `https://query1.finance.yahoo.com/v8/finance/chart/NVDA?range=5d&interv` | `json_obj keys=['chart']` |

## Notes & Operational Notices

- **`open_waters_ais`** (LIVE_OK): Drop-in replacement for stream.aisstream.io (sunset 2026-12-31). /v1/stream works anonymously; /v0/stream compat uses token. Mixed upstream licenses; AISHub ~1 min lag.
- **`digitraffic_ais`** (LIVE_OK): Zero-key live Baltic AIS GeoJSON (~800-1500 vessels). Requires Digitraffic-User header.
- **`barentswatch_ais`** (AUTH_GATED): Env-gated OAuth2 client credentials for Norwegian coastal AIS.
- **`gfw`** (AUTH_GATED): Non-commercial token gated. ~72h lag (259200s) for AIS-derived encounters/loitering/port_visits + SAR vessels.
- **`imf_portwatch`** (LIVE_OK): 28 chokepoints + 2099 ports. OPERATIONAL NOTICE: announced temporary update suspension in early 2027 due to AIS vendor transition.
- **`emodnet`** (LIVE_OK): Metadata & WMS tile config only (no multi-GB raster dumps).
- **`ais_stream`** (SUNSET): SUNSET 2026-12-31. Live WS deprecated; CSV/Parquet open archive importers preserved for DMA/MarineCadastre.
- **`adsb_lol`** (LIVE_OK): ODbL 1.0, ~500 req/day anon (~1k with key). Fetches /v2/mil + AOI /v2/point slices + globe_history archive support.
- **`avio_adsb`** (LIVE_OK): Verified live at avioadsb.org/v1/{acars,adsc}. Strict cap: 1 req/10s / 100 req/day anon (optional AVIOADSB_KEY). Non-commercial CC BY-NC 4.0.
- **`adsb_fi`** (MAINTENANCE): Uses v3 /lat/lon/dist (never deprecated v2 /v2/lat/lon/dist) and /v2/mil. ~1 req/s anon, non-commercial.
- **`airplanes_live`** (AUTH_GATED): Historically returned HTTP 403 requiring prior email contact. Adapter skips gracefully without retry spam.
- **`opensky_adsb`** (LIVE_OK): ~400 credits/day anon; optional OAuth2 client credentials unlock ~4,000 credits/day.
- **`gpsjam`** (LIVE_OK): Daily aggregate (time_precision='day', NOT real-time). Score = max(0, bad-1)/(good+bad). Cross-check NOAA SWPC Kp!
- **`celestrak_tle`** (LIVE_OK): Polite >=6h cache. Propagated via sgp4 strictly using TLEs with ingested_at <= T_k.
- **`satnogs`** (LIVE_OK): Metadata + transmitter records joined to satellite_tles by norad_id.
- **`cdse_sar`** (LIVE_OK): Quicklook CA-CFAR zero-key; full GRD download gated behind CDSE_USERNAME/PASSWORD. Tolerates occasional platform outages.
- **`noaa_swpc`** (LIVE_OK): Critical false-positive filter for GPSJam: suppresses ew_jamming_candidate when Kp >= 5.
- **`nasa_firms`** (AUTH_GATED): VIIRS_NOAA20_NRT + VIIRS_NOAA21_NRT (~5,000 tx / 10 min with FIRMS_MAP_KEY).
- **`open_meteo`** (LIVE_OK): Zero-key Forecast + Marine + CAMS AQ (~600/min, ~10k/day). Non-commercial CC BY 4.0.
- **`noaa_gfs`** (LIVE_OK): Fetches .idx index metadata only (no multi-GB GRIB downloads). Open-Meteo serves as lightweight grid fallback.
- **`rainviewer`** (LIVE_OK): Latest radar frame timestamps for Deck.gl precipitation tile overlay.
- **`ign_eq`** (LIVE_OK): High-density Iberian/Alboran seismicity complementing USGS.
- **`gdacs`** (LIVE_OK): Earthquakes, cyclones, floods, droughts, volcanoes worldwide via GDACS RSS XML (REST /MAP requires Eventtype param).
- **`nasa_eonet`** (LIVE_OK): Open natural events (wildfires, storms, volcanoes, sea ice).
- **`nws_alerts`** (LIVE_OK): Requires custom User-Agent header. Polygon alerts stored in events + infra_geometries.
- **`openaq`** (AUTH_GATED): v3 API requires X-API-Key header.
- **`safecast`** (LIVE_OK): CC0 radiation samples. Explicitly labeled sparse/historical coverage when timestamps are old.
- **`openzenith`** (LIVE_OK): Metadata probe only (no multi-GB DEM downloads).
- **`osm_dense`** (LIVE_OK): Tiled 2x2 Overpass queries with remark/cap truncation guards.
- **`telegeography`** (LIVE_OK): Non-commercial CC BY-NC-SA. Fetches cable-geo.json + landing-point-geo.json.
- **`gem_energy`** (LIVE_OK): Direct download often form-gated; supports --from-file CSV/GeoJSON cleanly without scraping.
- **`entsoe`** (AUTH_GATED): Env-gated securityToken; republication restrictions apply outside CC BY 4.0.
- **`gie_agsi_alsi`** (AUTH_GATED): ~2-day lag. Mandatory 4-bug guards: HTTP 200 bad-key body, UK code GB*, '-' -> NULL, full_pct in [0, 105].
- **`ree`** (LIVE_OK): Zero-key Spanish grid demand, generation mix & interconnections.
- **`elexon_bmrs`** (LIVE_OK): Zero-key UK generation mix & system prices.
- **`entsog`** (LIVE_OK): EU cross-border natural gas physical flow operational data.
- **`public_cams`** (LIVE_OK): TfL JamCams + Fintraffic + Spain DGT probe. Metadata & snapshot URLs ONLY (zero video archiving!).
- **`kiwisdr`** (LIVE_OK): Community mirror of public KiwiSDR directory (rx.linkfanel.net unreachable). Clickable RF URLs ONLY (zero audio recording!).
- **`gdelt_events`** (LIVE_OK): HTTPS upgraded; filtered to active AOIs to cap Bronze disk.
- **`opensanctions`** (LIVE_OK): Non-commercial daily bulk. Extracts IMO/MMSI/LEI/ISIN/ICAO24 into sanction_entries + entity_identifiers.
- **`acled`** (AUTH_GATED): Free myACLED OAuth; non-commercial / no redistribution.
- **`ucdp`** (AUTH_GATED): Reported in maintenance as of 2026-12-14. Handles 5xx/maintenance gracefully.
- **`reliefweb`** (AUTH_GATED): v2 ONLY (v1 deprecated end of Q1 2026). Requires approved appname param.
- **`deepstate`** (LIVE_OK): Probe only; skips cleanly if blocked/rate-limited/ToS-restricted.
- **`cloudflare_radar`** (AUTH_GATED): Bearer token required for Radar API v4 (HTTP 400 code 9106 without Authorization header).
- **`cisa_kev`** (LIVE_OK): Zero-key JSON catalog into cyber_advisories + feed_items.
- **`ioda_ripestat`** (LIVE_OK): Monitors ES, MA, PT, GI, UA, TW, IR, EG across IODA + RIPEstat.
- **`abuse_ch`** (AUTH_GATED): Post-2026-10-21 mandate: env-gated ABUSECH_AUTH_KEY (never call retired unauth endpoints).
- **`sec_edgar`** (LIVE_OK): Vertical #1 tickers (NVDA..GD). Mandatory custom User-Agent (SEC_EDGAR_USER_AGENT) & <=8 req/s.
- **`gleif`** (LIVE_OK): Zero-key LEI + direct/ultimate parent corporate ownership graph edges.
- **`fred_alfred`** (AUTH_GATED): Env-gated FRED_API_KEY (~120 req/min). Preserves exact realtime_start/end ALFRED vintages.
- **`cftc_cot`** (LIVE_OK): Weekly legacy/disaggregated positioning via public CFTC Socrata API (lag ~3 days Fri release).
- **`market_eod`** (LIVE_OK): Strictly labeled EOD_DELAYED (zero intraday claims). Stooq CSV gated behind HTML challenge; uses Yahoo public chart EOD + ECB FX CSV.

## NOTAM & Airspace Feed Probe — Cuba / Florida Strait (`2026-12-28`)

Probed zero-key public NOTAM / airspace endpoints for FIR **`MUFH`** (Havana) and **`KZMA`** (Miami) / **`W-174C`**:

| Endpoint | Query / Target | HTTP Status | Result | Notes |
| --- | --- | --- | --- | --- |
| `https://notamsearch.faa.gov/notamSearch/search` | `MUFH` / `KZMA` | DNS `NXDOMAIN` (`Errno -2`) | `UNREACHABLE` | Legacy hostname no longer resolves. |
| `https://www.notams.faa.gov/dinsQueryWeb/...` | `MUFH` / `KZMA` | DNS `NXDOMAIN` (`Errno -2`) | `UNREACHABLE` | Legacy DINS hostname no longer resolves. |
| `https://external-api.faa.gov/notamapi/v1/notams` | `?icaoLocation=MUFH` | **`401 Unauthorized`** | `AUTH_GATED` | Requires FAA NOTAM API client credentials. |
| `https://notams.aim.faa.gov/notamSearch/search` | POST `MUFH` & `KZMA` | **`403 Forbidden`** | `BOT_BLOCKED` | Akamai Edge `Access Denied` (HTML SPA `nsapp.html` returns `200`, API blocked). |
| `https://www.autorouter.aero/api/notam` | `?itemas=["MUFH"]` & `["KZMA"]` | **`401 Unauthorized`** | `AUTH_GATED` | Valid JSON-array query requires account bearer auth (`400` without JSON brackets). |
| `https://api.autorouter.aero/v1.0/notam` | `?itemas=["MUFH"]` & `["KZMA"]` | **`401 Unauthorized`** | `AUTH_GATED` | Same auth requirement as web API. |
| `https://tfr.faa.gov/tfrapi/exportTfrList` | Active US TFR list | **`200 OK`** | `LIVE_OK` (US/ZMA only) | Live JSON (`59` TFRs, incl. `5` FL/`ZMA`/`ZJX` e.g. `6/5945` Key West, `6/5169` Mayport). Does **not** cover Cuban `MUFH` FIR. |
| `https://aviationweather.gov/api/data/metar` | `MUHA,KMIA,KNQX,MUGM` | **`200 OK`** | `LIVE_OK` | Live zero-key METAR observations incl. Havana (`MUHA`) & Guantánamo (`MUGM`). |
| `https://aviationweather.gov/api/data/airsigmet` | Active SIGMET/AIRMET | **`200 OK`** | `LIVE_OK` | Zero-key JSON advisories (no `MUFH` military NOTAMs). |
| `https://api.core.openaip.net/api/airports` | `?country=CU` | **`403 Forbidden`** | `AUTH_GATED` | Requires OpenAIP user API key. |

**Decision:** No unauthenticated zero-key feed provides Cuban **`MUFH`** military/FIR NOTAMs without bot-blocking or credentials. Per strict honesty rules, no NOTAM scraper/bypass was added; `tfr.faa.gov/tfrapi/exportTfrList` is verified `LIVE_OK` for US **`KZMA`/`ZJX`** TFRs only.

## Cuba Full-Island & Caribbean Theater Expansion Probes (`2026-12-28`)

| Endpoint | Target | HTTP Status | Result | Notes |
| --- | --- | --- | --- | --- |
| `https://www.easa.europa.eu/en/domains/air-operations/czibs/czib-2026-10` | **EASA CZIB-2026-10** | **`200 OK`** | **`LIVE_OK`** | Active (`28/12/2026` → `04/01/2027`): *"All altitudes/flight levels in the airspace of FIR Habana (MUFH)"*, Cuba. |
| `https://raw.githubusercontent.com/vatsimnetwork/vatspy-data-project/master/Boundaries.geojson` | **`MUFH` / `KZMA` FIR** | **`200 OK`** | **`LIVE_OK`** | `2.42 MB` GeoJSON containing `MultiPolygon` boundaries for `MUFH`, `KZMA`, `MKJK`, `MDCS`, `MTEG`, `MMFR`. |
| `https://raw.githubusercontent.com/openflightmaps/ofmx/master/fir.json` | FIR GeoJSON alt | **`404`** | `MISSING` | Not present. |
| `https://raw.githubusercontent.com/vatsimnetwork/simaware-tracon-project/main/Boundaries.geojson` | TRACON GeoJSON | **`404`** | `MISSING` | Not present. |
| `https://aviationweather.gov/api/data/metar` | `MUHA,MUVR,MUCU,MUGM,KEYW,KTPA,KJAX,MDSD` | **`200 OK`** | **`LIVE_OK`** | All 8 METAR stations live (ceiling/visibility/wind/temp). |
| `https://aviationweather.gov/api/data/taf` | `MUHA,MUVR,MUCU,MUGM,KEYW,KTPA,KJAX,MDSD` | **`200 OK`** | **`LIVE_OK`** | All 8 TAF forecasts live. |
| `https://fl511.com/map/mapIcons/Cameras` | FL511 Public Cams | **`200 OK`** | **`LIVE_OK`** | `5,038` cameras (`1,017` South FL / Keys). Metadata & link references ONLY — zero video archiving. |
| `https://api.tidesandcurrents.noaa.gov/api/prod/datagetter?station=8724580` | NOAA CO-OPS Key West | **`200 OK`** | **`LIVE_OK`** | Live wind/met data at `24.5557, -81.8079`. |
| `https://www.ndbc.noaa.gov/data/realtime2/42056.txt` | NOAA NDBC Buoy 42056 | **`200 OK`** | **`LIVE_OK`** | Yucatan Basin real-time marine buoy text feed. |
| `nasa_firms` / `cloudflare_radar` / `cdse_sar` full GRD | Optional auth feeds | — | `skipped_auth` | `FIRMS_MAP_KEY`, `CLOUDFLARE_RADAR_TOKEN`, and `CDSE_CLIENT_ID` are not configured in env. |
