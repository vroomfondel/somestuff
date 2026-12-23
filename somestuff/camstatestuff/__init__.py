"""camstatestuff — decide from a camera snapshot whether a swing gate is closed.

OpenCV detector (anchor alignment, zone scores, boolean decision rule), YAML configuration with a local override
file, a Typer CLI for data collection and evaluation, and a poll service that publishes the state over MQTT.
"""

__version__ = "0.0.3"

__all__ = ["__version__"]
