# Changelog

## 0.1.0 (first public release)

- OCPP 1.6 bridge for the Huawei SCharger with an HTTP API for evcc custom chargers
- Pause and resume by remote stop and remote start, power control in watts
- Retries with limits, recovery of transactions that deliver no power, filter for implausible meter readings
- State survives restarts of the bridge and reconnects of the charger
- Installer with a hardened systemd service
- Dockerfile and Compose file
- Simulator and automated tests
