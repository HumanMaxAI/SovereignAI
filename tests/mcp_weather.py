"""Read-only weather tools for the isolated MCP test stack."""

import httpx
from mcp.server.mcpserver import MCPServer

server = MCPServer("weather")


def fetch(latitude: float, longitude: float, **params):
    if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
        raise ValueError("Invalid latitude or longitude")
    response = httpx.get(
        "https://api.open-meteo.com/v1/forecast",
        params=dict(latitude=latitude, longitude=longitude, timezone="auto", **params),
        timeout=12,
    )
    response.raise_for_status()
    return {
        "source": "Open-Meteo https://open-meteo.com/ (CC BY 4.0)",
        **response.json(),
    }


@server.tool()
def current_weather(latitude: float, longitude: float) -> dict:
    """Get current temperature, humidity, precipitation, WMO weather code and wind at coordinates."""
    return fetch(
        latitude,
        longitude,
        current="temperature_2m,relative_humidity_2m,precipitation,weather_code,wind_speed_10m",
    )


@server.tool()
def daily_forecast(latitude: float, longitude: float, days: int = 3) -> dict:
    """Get daily highs, lows, WMO codes and precipitation probability for 1-7 days including today."""
    if not 1 <= days <= 7:
        raise ValueError("days must be 1-7")
    return fetch(
        latitude,
        longitude,
        forecast_days=days,
        daily="temperature_2m_max,temperature_2m_min,weather_code,precipitation_probability_max",
    )


if __name__ == "__main__":
    server.run("streamable-http", host="0.0.0.0", port=8000, stateless_http=True)
