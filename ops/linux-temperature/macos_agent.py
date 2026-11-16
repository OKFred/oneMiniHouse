#!/usr/bin/env python3
"""Read Apple Silicon package temperatures and reuse the durable MQTT agent."""
import argparse
import importlib.util
import json
import math
import subprocess
from pathlib import Path


spec = importlib.util.spec_from_file_location("temperature_core", Path(__file__).with_name("agent.py"))
core = importlib.util.module_from_spec(spec)
spec.loader.exec_module(core)

MACMON_PATHS = ("/opt/homebrew/bin/macmon", "/usr/local/bin/macmon")
TEMPERATURES = (("cpu_temp_avg", "cpu_temperature_c"), ("gpu_temp_avg", "gpu_temperature_c"))


def validate(config):
    if not isinstance(config, dict) or set(config) - {"site_id", "gateway_id", "device_id", "interval_seconds", "mqtt", "queue", "macmon_path"}:
        raise ValueError("Unexpected macOS configuration")
    core.validate_common(config)
    if config.get("macmon_path") not in MACMON_PATHS:
        raise ValueError("macmon must use its explicit Homebrew path")
    return config


def parse_reading(output):
    if len(output) > 65536:
        raise ValueError("macmon response exceeds limit")
    value = json.loads(output)
    if not isinstance(value, dict) or not isinstance(value.get("temp"), dict):
        raise ValueError("Invalid macmon response")
    metrics, missing = {}, []
    for field, metric in TEMPERATURES:
        temperature = value["temp"].get(field)
        # macmon's absent/unsupported sensors may be zero; never publish that sentinel.
        if type(temperature) not in (int, float) or not math.isfinite(temperature) or not 0 < temperature <= 150:
            missing.append(metric)
        else:
            metrics[metric] = temperature
    return metrics, missing


def collect_samples(config):
    metrics, missing = {}, [metric for _, metric in TEMPERATURES]
    error = None
    try:
        result = subprocess.run([config["macmon_path"], "pipe", "-s", "1", "-i", "1000"],
                                check=True, capture_output=True, text=True, timeout=5,
                                env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
        metrics, missing = parse_reading(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        error = "macmon_read_failed"
    sample = core.envelope(config, metrics, missing)
    sample["source"] = {"driver": "macos-temperature-mqtt", "temperature_source": "macmon",
                        "missing_metrics": missing}
    if error:
        sample["source"]["macmon_error"] = error
    state = {**sample, "source": dict(sample["source"]), "quality": "degraded" if missing else "ok"}
    if not metrics:
        state["read_time_utc"] = None
    return sample, None, state, None, None, None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--data", required=False)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--read-once", action="store_true")
    args = parser.parse_args()
    config = validate(json.loads(Path(args.config).read_text()))
    if args.check:
        print("configuration valid")
    elif args.read_once:
        _, _, state, _, _, _ = collect_samples(config)
        print(core.encode(state))
        if state["quality"] != "ok":
            raise SystemExit(2)
    else:
        if not args.data or not Path(args.data).is_absolute():
            parser.error("--data must be an absolute state directory")
        core.run(config, Path(args.data), collector=collect_samples)


if __name__ == "__main__":
    main()
