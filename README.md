# GA014

Home Assistant integration for the Midea GA014 central-AC gateway (HTTP over RS-485).

```yaml
ga014:
  host: 192.168.31.11          # startup hint only (optional)
  subnet: 192.168.31.0/24      # subnet to scan when the gateway IP changes (optional)
  temperature_offset: -2.2     # offset added to every room temperature, °C (optional)
  temperature_offsets:         # per-indoor-unit override, keyed by unit id (optional)
    4: -2.2
```

The gateway gets its address over DHCP. The integration remembers the last working
address in `.ga014_host` and scans `subnet` when the gateway stops answering, so a
changed IP does not require editing `configuration.yaml` or restarting HA.
