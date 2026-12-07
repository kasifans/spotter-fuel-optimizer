# FuelRoute Optimizer — routing implementation

## Files included

Copy these files into the existing Django project:

- `optimizer/services/routing_service.py`
- `optimizer/services/fuel_optimizer.py`
- `optimizer/views.py` (replace existing file)
- `optimizer/urls.py` (replace existing file)

No model changes, migrations, settings changes, or new dependencies are required.

## API

`POST http://127.0.0.1:8000/api/v1/optimize-route/`

Example JSON body:

```json
{
  "start_location": "Chicago, IL",
  "destination_location": "Dallas, TX",
  "max_range_miles": 500,
  "mpg": 10,
  "corridor_miles": 20
}
```

The Geoapify key is read from the existing `GEOAPIFY_API_KEY` setting.
The service makes two Geoapify geocoding requests and one OSRM route request.

## Fuel and data assumptions

- The vehicle starts with a full tank; initial fuel cost is excluded.
- Maximum range defaults to 500 miles.
- Fuel economy defaults to 10 MPG.
- A selected station buys only enough fuel to reach the next selected stop or destination.
- Only stations with `geocoding_status=VERIFIED` and non-null coordinates are considered.
- If a station has multiple distinct recorded prices, it is excluded. The CSV has no timestamp or fuel-grade field, so the code does not guess which conflicting observation is current.
- A station is considered near the route when its straight-line distance from the route geometry is within `corridor_miles` (default 20). Actual road detour distances are not calculated.
- OSRM route geometry and distance come from the public OSRM demo service.

## Install

From the `backend` directory, copy the files to their matching locations, then run:

```powershell
python manage.py check
python -m compileall optimizer
python manage.py runserver
```

Swagger: `http://127.0.0.1:8000/api/docs/`

Health check: `http://127.0.0.1:8000/api/v1/health/`

## Important current-data limitation

Only a few stations currently have verified coordinates. Many routes will therefore return HTTP 422 with a clear explanation if there are not enough verified stations to bridge the route within the 500-mile range. This is intentional: the API does not fabricate station coordinates or silently use unverified locations.
