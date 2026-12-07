# FuelRoute Optimizer

A Django REST API that helps drivers plan fuel-efficient road trips using route information, fuel station locations, and retail fuel prices.

The project combines **Geoapify**, **OpenStreetMap**, and **OSRM** to calculate driving routes and identify suitable fuel stops based on vehicle range and fuel economy.

**Repository:** [github.com/kasifans/spotter-fuel-optimizer](https://github.com/kasifans/spotter-fuel-optimizer)

---

## Overview

Fuel prices can vary between locations, so choosing where to refuel can make a difference to the overall trip cost.

FuelRoute Optimizer takes a starting location and destination, calculates a driving route, and evaluates available fuel stations along the route.

The optimizer considers:

- Maximum vehicle range
- Vehicle fuel economy (MPG)
- Fuel station locations
- Available retail fuel prices
- Distance between selected stops

The goal is to find a feasible route with a lower estimated fuel cost.

## Features

- **Route calculation:** Generates driving routes using OSRM.
- **Location search:** Converts US locations into geographic coordinates using Geoapify.
- **Fuel station database:** Stores station details and fuel prices from the supplied dataset.
- **Fuel cost optimization:** Uses a dynamic programming approach to select fuel stops.
- **Range management:** Considers vehicle range and fuel consumption when planning stops.
- **API documentation:** Provides interactive API documentation through Swagger.
- **Data validation:** Cleans and validates fuel price records before importing them.

## Technology Stack

| Area | Technology |
|---|---|
| Backend | Python, Django 6.1.4 |
| API | Django REST Framework |
| API Documentation | drf-spectacular, Swagger UI |
| Database | SQLite |
| Geocoding | Geoapify |
| Map Data | OpenStreetMap |
| Routing | OSRM |
| Geospatial Processing | Shapely, PyProj |
| Data Processing | Pandas |

## Project Structure

```text
spotter-fuel-optimizer/
│
├── backend/
│   ├── config/
│   ├── optimizer/
│   │   ├── management/
│   │   ├── migrations/
│   │   ├── services/
│   │   │   ├── dataset_processor.py
│   │   │   ├── fuel_optimizer.py
│   │   │   ├── geocoding_service.py
│   │   │   └── routing_service.py
│   │   ├── models.py
│   │   ├── tests.py
│   │   ├── urls.py
│   │   └── views.py
│   └── manage.py
│
├── data/
│   ├── fuel-prices.csv
│   └── processed/
│
├── requirements.txt
└── .gitignore
```

## Getting Started

### 1. Clone the repository

```bash
git clone https://github.com/kasifans/spotter-fuel-optimizer.git
cd spotter-fuel-optimizer
```

### 2. Create a virtual environment

```bash
python -m venv .venv
```

Activate it on Windows:

```powershell
.\.venv\Scripts\Activate.ps1
```

### 3. Install dependencies

```bash
pip install -r requirements.txt
```

### 4. Configure the API key

Create a `.env` file in the project root:

```env
GEOAPIFY_API_KEY=your_geoapify_api_key
```

Get an API key from [Geoapify](https://www.geoapify.com/).

Keep your actual API key private. Never commit the `.env` file.

### 5. Set up the database

Move into the backend directory:

```bash
cd backend
```

Apply database migrations:

```bash
python manage.py migrate
```

Import the processed fuel station dataset:

```bash
python manage.py import_fuel_data
```

### 6. Start the development server

```bash
python manage.py runserver
```

The API will be available at:

`http://127.0.0.1:8000/`

## API Endpoints

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/v1/health/` | Check API health |
| POST | `/api/v1/optimize-route/` | Calculate an optimized fuel route |

### Interactive API Documentation

Swagger UI:

`http://127.0.0.1:8000/api/docs/`

You can use Swagger to submit requests and inspect API responses directly from your browser.

## Example API Request

**Endpoint:**

`POST /api/v1/optimize-route/`

**Request body:**

```json
{
  "start_location": "Tulsa, OK",
  "destination_location": "Oklahoma City, OK",
  "max_range_miles": 500,
  "mpg": 10,
  "corridor_miles": 20
}
```

**Parameters:**

| Parameter | Description |
|---|---|
| `start_location` | Starting US location |
| `destination_location` | Destination US location |
| `max_range_miles` | Maximum distance the vehicle can travel |
| `mpg` | Vehicle fuel economy |
| `corridor_miles` | Maximum station distance from the route corridor |

The response includes route information, route geometry, optimization results, selected fuel stops, and estimated fuel cost.

## How It Works

1. **Location Geocoding:** Geoapify converts the starting point and destination into coordinates.
2. **Route Generation:** OSRM calculates the driving route between the two locations.
3. **Station Selection:** The system identifies verified fuel stations located within the configured route corridor.
4. **Price Validation:** Stations with conflicting fuel prices are excluded because the dataset does not contain timestamps or fuel-grade information.
5. **Cost Optimization:** A dynamic programming algorithm evaluates possible refuelling sequences while considering the vehicle's range and fuel consumption.
6. **API Response:** The API returns route details, selected stops, and estimated fuel cost.

## Running Tests

Run the test suite from the backend directory:

```bash
python manage.py test optimizer
```

The tests cover:

- Routes that do not require refuelling
- Single-stop fuel optimization
- Multiple fuel stops
- Infeasible routes
- Conflicting fuel prices
- Invalid vehicle range
- Invalid route distance

## Dataset

The project uses the supplied fuel price dataset.

The data processing pipeline:

- Removes exact duplicate records.
- Validates station details and fuel prices.
- Separates US and non-US records.
- Identifies unique fuel stations.
- Generates a data quality report.

The processed dataset contains **7,505 valid US fuel price records representing 6,626 unique stations**.

## Current Limitations

- Only stations with verified geographic coordinates and unambiguous prices are considered for optimization.
- Bulk geocoding of the complete station dataset has not been completed.
- Station proximity is measured against the route corridor; individual road detours are not calculated.
- The optimizer assumes the vehicle starts with a full tank. The initial tank cost is excluded from the estimated trip cost.
- Fuel purchases are calculated for the next selected route segment; bulk purchases for future segments are not modelled.
- OSRM's public demo service is used for routing and is subject to its availability and usage policies.

An infeasible optimization response means the currently verified station data cannot establish a valid refuelling sequence for that route. It does not necessarily mean that no real-world fuel stations exist along the journey.

## Future Improvements

- Expand verified fuel station coverage.
- Add road-distance calculations for station detours.
- Improve fuel price history and fuel-grade handling.
- Add map visualization for routes and selected stops.
- Improve routing reliability with a dedicated routing service.

---

**Built with Python, Django, and open mapping technologies.**