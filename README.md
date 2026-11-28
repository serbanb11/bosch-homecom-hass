# Bosch HomeCom Easy for Home Assistant

[![version](https://img.shields.io/github/manifest-json/v/serbanb11/bosch-homecom-hass?filename=custom_components%2Fbosch_homecom%2Fmanifest.json&color=slateblue)](https://github.com/serbanb11/bosch-homecom-hass/releases/latest)
[![HACS](https://img.shields.io/badge/HACS-Custom-orange.svg?logo=HomeAssistantCommunityStore&logoColor=white)](https://github.com/hacs/integration)

A Home Assistant custom integration for Bosch HomeCom Easy-connected appliances. Cloud-polling, pure async, automatic token refresh, with optional read-only local network access for K 40 RF gateways.

> **Disclaimer:** This project is not affiliated with Bosch or Home Assistant.

## Supported Devices

| Device Type | Examples |
|-------------|----------|
| **RAC** | Climate Class 3000i\*, 5000i, 6000i |
| **K30 / K40** | Bosch boilers, Bosch Compress 5800i/6800i heat pumps, Buderus Logatherm WLW 186i (MX300) |
| **ICOM** | IVT Aero Series, Bosch Compress 7000i/7001i AW heat pumps |
| **RRC2** | Bosch thermostats (CT200) |
| **WDDW2** | Hydronext 5700s water heaters |
| **Commodule** | Wallbox 7000i EV chargers |
| **bacon_rac** | Matter-commissioned ACs, including Midea-based units (Climate 3000i/5000i/6000i/7000i) |
| **bacon_ap** | Matter-commissioned air purifiers (Air 4000i) |
| **bacon_dh** | Matter-commissioned dehumidifiers (Dry 4000i / 6000i / 8000i) |

:exclamation: **Midea-based ACs commissioned over Matter are supported as `bacon_rac` devices, Air 4000i air purifiers as `bacon_ap` and Dry 4000i / 6000i / 8000i dehumidifiers as `bacon_dh`. All show up in the device list as `bacon_rac` — the type is only known once the integration connects — so select the purifier or dehumidifier as you would an AC. If you see no devices after setup, those devices are not supported.**

## Installation

### Marketplace / HACS (Recommended)

[![Open your Home Assistant instance and open this repository in the Marketplace or HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=serbanb11&repository=bosch-homecom-hass&category=integration)

1. Click the button above. It opens the repository in the Marketplace (Home Assistant 2026.11 and later) or in HACS, and offers to add it if it is not known yet.
2. Download **Bosch HomeCom**.
3. Restart Home Assistant if asked.

[![Open your Home Assistant instance and start setting up Bosch HomeCom.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=bosch_homecom)

<!-- ha-marketplace:exclude-start -->
Without the button: in HACS, go to **Integrations** > **Custom repositories**, add `https://github.com/serbanb11/bosch-homecom-hass` as an **Integration**, then search for **Bosch HomeCom** and download it.
<!-- ha-marketplace:exclude-end -->

### Manual

Copy `custom_components/bosch_homecom/` into your Home Assistant `config/custom_components/` directory and restart.

## Setup

The integration requires an authorization code from the Bosch SingleKey ID login flow.

1. Go to **Settings** > **Devices & Services** > **Add Integration** > **Bosch HomeCom**
2. Enter your SingleKey ID **username**
3. Open the [authorization URL](https://singlekey-id.com/auth/connect/authorize?state=nKqS17oMAxqUsQpMznajIr&nonce=5yPvyTqMS3iPb4c8RfGJg1&code_challenge=Fc6eY3uMBJkFqa4VqcULuLuKC5Do70XMw7oa_Pxafw0&redirect_uri=com.bosch.tt.dashtt.pointt://app/login&client_id=762162C0-FA2D-4540-AE66-6489F189FADC&response_type=code&prompt=login&scope=openid+email+profile+offline_access+pointt.gateway.claiming+pointt.gateway.removal+pointt.gateway.list+pointt.gateway.users+pointt.gateway.resource.dashapp+pointt.castt.flow.token-exchange+bacon+hcc.tariff.read&code_challenge_method=S256&style_id=tt_bsch) in a private browser window (the setup dialog shows the link for your brand) and log in with your credentials
4. After the login the page seems to do nothing. That is expected: SingleKey redirects to the HomeCom app (`com.bosch.tt.dashtt.pointt://app/login?code=…`), which the browser cannot open
5. In Chrome or Edge, press `F12` now and open the **Console** tab. Copy the red line `Failed to launch 'com.bosch.tt.dashtt.pointt://app/login?code=…'` (the console keeps it, even though you opened it after the login)
6. Paste the whole line into Home Assistant and select your devices. The full URL or just the code value (ends in `-1`) works too

> **Tip:** Use a private/incognito window and complete setup quickly -- the code is single-use and expires fast.

> **Tip:** Alternatively, open the **Network** tab in Developer Tools (`F12`) *before* logging in. After the redirect fails, find the request containing `code=` and copy it.
>
> ![Authorization Code](./img/login.png)

> **Tip:** The login needs a desktop browser. Mobile browsers have no developer tools, and with the HomeCom app installed the phone may hand the code to the app instead.

> **Tip:** As an alternative to capturing the code manually via Developer Tools, you can use the community-made [SingleKey Code Catcher](https://github.com/Tozzi89/SingleKey-Code-Catcher) Firefox add-on, which tracks the login flow and lets you copy the code directly (see [#142](https://github.com/serbanb11/bosch-homecom-hass/issues/142)). Note: this is a third-party tool, not maintained by this project.

> **Note (`bacon_rac` only):** Matter-commissioned ACs need a dedicated SingleKey ID account for Home Assistant. SingleKey allows only one active session per account, so logging into the HomeCom Easy app with the same account logs Home Assistant out. Create a separate account for HA and share these devices with it. Other device types are unaffected.

## What You Get

| Platform | RAC | K30/K40/RRC2 | ICOM | WDDW2 | Commodule |
|----------|-----|--------------|------|-------|-----------|
| Climate | HVAC modes, fan, swing, presets | Heating circuits with away mode | Heating circuits with temporary setpoint | -- | -- |
| Water Heater | -- | Operation mode | Operation mode | Operation mode + target temp | -- |
| Select | Airflow, programs | DHW/HC modes, away, holiday, ventilation summer bypass | DHW/HC modes, away, switch program A/B | -- | Charging strategy |
| Sensor | Notifications | Notifications, DHW, HC status + per-circuit supply temperature and setpoint, heat source, compressor and electric heater status (incl. defrost), lifetime energy per mode (incl. gas boiler burner input), outdoor temp, solar thermal circuits, ventilation filter remaining time, daily energy recordings, boiler system pressure (RRC2), [local-only readings](#local-network-access-k-40-rf) (K40 only) | Notifications, DHW temp + setpoint, HC status + per-circuit supply temperature, heat source, supply temp, modulation, system pressure, heat demand, working time, outdoor temp, daily energy recordings | Notifications, temperatures, flow, fan speed, today's water, health status, power while heating | State, power, energy, temperature, phases, charge log |
| Switch | Plasmacluster, frost protection (setback mode) | -- | -- | -- | Lock, auth, RFID secure |
| Fan | -- | Ventilation zones | Ventilation zones | -- | -- |
| Binary Sensor | -- | Thermostat RF connectivity; heating active, standby, emergency mode, PV contact; heating-circuit pump status (K40 local only) | Holiday period active per circuit | -- | Network connectivity |
| Number | -- | Ventilation summer-bypass duration | Heat curve base/end point, summer/winter threshold (when the device reports them as writable), comfort and eco setpoints per circuit | -- | Electricity price |

**Matter-commissioned devices (`bacon_rac`, `bacon_ap`, `bacon_dh`):** an AC gets a climate entity (modes, fan, swing, target temperature with the bounds the unit advertises), one switch per comfort feature the unit reports (Boost, Ionizer, Sleep, Eco, 8 °C heating, …), the last reported room temperature with its own timestamp, connectivity and signal quality. An Air 4000i air purifier gets a fan entity (auto/manual/silent as presets, the manual speed as percentage — in auto and silent the device picks the speed itself, so none is shown, as in the app), child lock / light ring / display switches, turn-on and turn-off timers, and air quality (good/OK/poor/bad, as the light ring), PM2.5 and filter capacity sensors, each with a `measured_at` attribute because the device publishes readings on its own schedule. A filter-reset button exists but is disabled by default: the HomeCom app never writes that field, so its effect is unverified. A Dry dehumidifier gets a humidifier entity (on/off, target humidity, current humidity, and the Auto / Laundry / Night modes; the action shows idle once the target is reached), water tank full, defrosting and (on units with one) condensate pump binary sensors, humidity and room temperature sensors, a child lock switch, and a laundry timer in hours (0 = constant drying, only available in Laundry mode) with a sensor for when it ends. The dehumidifiers have no fan speed setting. The display switch is disabled by default because the app never writes it.

**Energy monitoring (`bacon_rac`):** for ACs that record it (the app's energy monitoring), the integration reads the unit's history from Bosch's history service every 15 minutes: lifetime electrical consumption for heating, cooling, dehumidifying and fan, and heat output for heating and cooling, in kWh and usable in the Energy dashboard; plus power, outdoor temperature and compressor frequency from the unit's newest extended record. The unit writes these records every 30 minutes, so the values lag by up to that much; the power, outdoor temperature and compressor frequency sensors carry a `measured_at` attribute and go unknown when the unit wrote nothing in the last two hours. Each sensor appears once the service has served its value, so a unit without energy monitoring gets none.

**Cloud hiccups:** the Bosch cloud occasionally times out a single poll. Up to 2 consecutive failed refreshes are ridden out on the last known values (logged at info level) before entities go unavailable, so a one-off timeout no longer takes the device down for a minute.

**Energy recordings:** today's compressor, electric heater, consumed and produced energy come from `/recordings/heatSources`. A K40 serves them under `emon/*`, an icom under `total/energyMonitoring/*`; both are requested and a sensor is created only once its data has actually been served, so a device gets exactly the recordings it has.

**Energy history (K30/K40/RRC2):** daily and hourly gas input in kWh from `/energy/history`, usable as a gas source in the Energy dashboard. An RRC2 (CT200) gets these, but not the recordings above, which are only read for K40 and icom. Each sensor appears once the gateway serves its history.

**Energy statistics (K30/K40):** each `emon/*` energy counter is also written to Home Assistant's long-term statistics as `bosch_homecom:<device id>_<counter>` (for example `bosch_homecom:101756851_heat_produced_total`), which the energy dashboard can use. The first time, the integration loads the history the cloud still keeps: hourly values for about ten days, daily values for about two months and monthly values back to the installation. A daily or monthly value is shown on the first hour of its day or month. After that it adds each hour from the regular recordings poll, with no extra requests, and after Home Assistant has been down it reads back the hours missed while the cloud still has them. A counter that only ever reports zero (hot water on a unit without a tank) gets no statistic.

In the energy dashboard, use either these statistics or the `emon` energy sensors above for the same counter, not both: they carry the same energy, which would then be counted twice.

### Local network access (K 40 RF)

A K 40 RF gateway on firmware **15.00.01 or newer** can also be read over your LAN, using the [Local API published by Bosch](https://github.com/bosch-home-comfort/api-docs). It is optional, set up per gateway, and **read-only**: every control still goes through the cloud, so the cloud account stays required.

Bosch lists these products as supported by the Local API:

| Product | Brand-specific names | What you can do |
|---------|----------------------|-----------------|
| K 40 RF / MX400 | Bosch Connect-Key K 40 RF, Buderus MX400, and K 40 RF for IVT, Vulcano, and Worcester | Read data from your connected heating system over your local network. |

It has been verified on a Bosch Connect-Key K 40 RF; reports from the other brands are welcome.

> **Not for the K 30 RF.** The K 30 has no Local API: it has a single button, no blue LED, and Bosch's *Local API access* document (6721127216) lists only the K 40 RF and MX400. A token request from a K 30 fails with "gateway not reachable" (see [#186](https://github.com/serbanb11/bosch-homecom-hass/issues/186)).

1. Go to **Settings** > **Devices & Services** > **Bosch HomeCom** > **Configure** > **Local network access (K 40 RF)**
2. On the gateway, press the **WLAN** and **Wireless** buttons together for about one second. It then accepts a token request for five minutes
3. Enter the gateway's hostname or IP address and the **Login** and **Pass** printed on its label, then submit

The integration reloads and adds:

- **Local-only sensors** the cloud does not offer: compressor and electric heater power (W), the refrigerant circuit (hot gas, suction gas, compressor, high/low pressure and condenser supply temperatures), compressor and outdoor fan speed, pump flow, and heating / hot water start and runtime counters. The less commonly useful ones are disabled by default
- **Heating-circuit pump status** binary sensors (`on` / `off`) for circuits whose status the gateway serves. These indicate the pump's reported operating state, not measured water flow, and they are the heating-circuit pumps rather than the DHW circulation pump or the heat-source primary pump; a missing resource creates no entity, and a local outage makes an existing entity unavailable
- A **Data source** diagnostic sensor (`both` / `local` / `cloud`), so a cloud outage can be told apart from a LAN problem
- **Values from the gateway in the existing entities:** readings the gateway also serves (outdoor, supply and return temperature, system pressure, modulation, heat demand, DHW temperature, heating circuit 1 mode and setpoint, ...) are taken from it, so they keep updating when the cloud is gone
- **Outage tolerance:** while the cloud fails or rejects the SingleKey login, or the login has expired, the gateway is still read. Cloud-only entities keep their last values for up to 5 refreshes and are empty after that, instead of the whole device going unavailable. An expired login still starts the reauth flow, and so does a rejected one once a forced token refresh fails too (if the refresh succeeds and the cloud still refuses, it counts as a cloud outage), and Home Assistant also starts from the gateway when the login is expired or the cloud is down at startup

To turn it off again, open the same step and tick **Remove local access for this gateway**; the token is also revoked on the gateway. The token never expires and is redacted from diagnostics. See the [K30 / K40 wiki page](https://github.com/serbanb11/bosch-homecom-hass/wiki/K30-K40-Devices#local-network-access-k-40-rf) for details and limitations.

### ICOM heat pump — DHW heating detection

The integration exposes `dhw1_current_setpoint` (the active DHW programme setpoint) and `dhw1_sensor` (actual tank temperature). These can be combined in `configuration.yaml` template sensors to detect heating activity that the cloud API does not expose directly:

```yaml
template:
  - binary_sensor:
      # ON when the DHW tank is being heated (actual temp more than 1 °C below setpoint)
      - name: "DHW Heating Active"
        unique_id: pac_ecs_en_chauffe
        device_class: running
        delay_on:
          seconds: 60
        state: >
          {% set actual = states('sensor.YOUR_DHW_SENSOR') | float(-1) %}
          {% set setpoint = states('sensor.YOUR_DHW_CURRENT_SETPOINT') | float(0) %}
          {{ actual > 0 and setpoint > actual + 1 }}

      # ON when the indoor module draws > 1200 W — indicates the backup electric
      # resistance heater is active (e.g. thermal disinfection / anti-legionella)
      - name: "Heat Pump Electric Resistance"
        unique_id: pac_resistance_electrique
        device_class: running
        delay_on:
          seconds: 30
        state: >
          {{ states('sensor.YOUR_INDOOR_MODULE_POWER') | float(0) > 1200 }}
```

The thermal disinfection (anti-legionella) programme runs at a scheduled day/time (`dhwCircuits/dhw1/tdweekDay` and `tddayTime`) using the built-in electric resistance, not the heat pump compressor — the backup heater binary sensor above reliably detects this event.

> **Tip:** Pair both binary sensors with [History Stats](https://www.home-assistant.io/integrations/history_stats/) to track cumulative DHW heating and resistance-heater run time per day and per month.

### Ventilation summer bypass

The summer-bypass `enable` toggle is a **manual override** that forces the bypass flap open for `duration` hours. Reading `enable = no` does **not** mean the flap is physically closed — the controller can still open it automatically when supply temperature falls below `minSupplyTemperature` or rises above `passiveCoolingSetpoint`. Both thresholds, plus the live `flapPower`, are exposed as attributes on the ventilation sensor for diagnosis.

## Documentation

See the **[Wiki](https://github.com/serbanb11/bosch-homecom-hass/wiki)** for full documentation:

- [Authentication details](https://github.com/serbanb11/bosch-homecom-hass/wiki/Authentication) -- step-by-step with screenshots
- [Entities reference](https://github.com/serbanb11/bosch-homecom-hass/wiki/Entities-Reference) -- complete entity list per device type
- [Custom services](https://github.com/serbanb11/bosch-homecom-hass/wiki/Custom-Services) -- DHW temperature, extra hot water, custom API queries
- [Template sensors](https://github.com/serbanb11/bosch-homecom-hass/wiki/Template-Sensors) -- energy tracking templates
- [Lovelace cards](https://github.com/serbanb11/bosch-homecom-hass/wiki/Lovelace-Cards) -- dashboard examples
- [Troubleshooting](https://github.com/serbanb11/bosch-homecom-hass/wiki/Troubleshooting) -- common issues and debug logging

## Acknowledgements

Special thanks to [RonNabuurs](https://github.com/RonNabuurs) for his valuable work on integrating **K30** support.

Special thanks to [SchnitzelKopf](https://github.com/SchnitzelKopf) for the **K40 local network access** work: implementing and testing the K 40 RF Local API support against real hardware, in both this integration and the `homecom_alt` library.
