# Home Assistant Inverter Axpert King

Home Assistant Integration for real-time data monitoring / edit settings of Axpert King (also known as Voltronic Axpert III) inverters via RS232-TCP Gateway or Serial Connection

Requires **Home Assistant 2026.5.0** or newer.

## Features

- Connect through an RS232-TCP gateway or directly through a serial port
- Read live values and config params from inverter
- Change inverter params (battery charge-discharge voltage / battery charge current / other inverter settings) (only if advanced mode ON)
- Battery profiles
- Add energy sensors for integration with energy usage
- Tracks daily energy consumption
- Sync inverter date and time

## Notes

Due to low baud rate in inverter this integration can be slow.

> [!CAUTION] 
> **DO NOT** activate **advanced settings** if you don't know how to setup battery voltages / charge current or anything else.  
> Changing setting without understanding can lead to **inverter or battery damage.**
> Any changes you are making to settings of your inverter with this integration you are doing on your own decision. There is no warranty if it will work correctly.
> ![image](https://raw.githubusercontent.com/astraliens/home-assistant-inverter-xpert-king/main/images/integration_inverter_settings.png)

## Battery profiles

A profile is a named set of battery settings. Add, edit or delete them under **Configure**. Apply a profile from the **Battery - Profile** entity on the device card.

Leave a voltage field empty, or leave a current on **Do not change**, to keep the value that is already on the inverter. Only the fields you fill in are written.

Voltage changes are accepted only while the inverter battery type is **User define**. The integration never changes battery type for you — switch it yourself first if your profile includes voltages.

Applying a profile **writes voltages and currents to the inverter**. Same caution as advanced settings: record the current battery values before the first apply, and do not use this if you don't know which setting can be applied to your battery. Incorrect settings can damage your battery or inverter.

![Add battery profile](https://raw.githubusercontent.com/astraliens/home-assistant-inverter-xpert-king/main/images/integration_inverter_profile_add.png)

## Connecting Inverter to HA

Choose one of the two ways below, then go to [Adding the integration](#adding-the-integration). You can [switch to the other one](#switching-between-tcp-and-serial) later.

### Connection by TCP gateway

To connect inverter to HA this way you need any RS232->TCP gateway (I've used HI-FLYING HF5142B, coz prefer wires, but you can use any other or try to connect it with esp32 / 8266 bridging it's serial to TCP socket). 8P8C connector should be plugged to PC port on inverter side and DB9 connector should be plugged in RS232->TCP gateway.
On gateway side you should configure TCP server to forward data from Serial port, it should be tcp server without authorisation (we will add auth in future if gateway will support it), you can choose any port to listen.

#### Serial params:
- Baud rate: 2400
- Data bit: 8
- Stop bit: 1
- Parity: None

![inverter_connection](https://raw.githubusercontent.com/astraliens/home-assistant-inverter-xpert-king/main/images/inverter_connection.jpg)
![HF5142B_connection](https://raw.githubusercontent.com/astraliens/home-assistant-inverter-xpert-king/main/images/HF5142B_connection.jpg)
![HF5142B_TCP_Server](https://raw.githubusercontent.com/astraliens/home-assistant-inverter-xpert-king/main/images/HF5142B_TCP_Server.jpg)

### Connection by serial port

You need a serial port on the Home Assistant server, or a USB to RS232 adapter. Plug the 8P8C connector into the PC port of the inverter and the DB9 connector into the serial port or the adapter.

> [!NOTE]
> The serial port connection has been tested only with a simulated inverter. It has not been tested on real hardware yet.

> [!WARNING]
> The inverter port is **RS232**, not TTL. A TTL (3.3 V / 5 V) serial adapter will not work and can be damaged.
> The connector wiring is shown in the [pinout photo](#connector-pinout) below. Check it against the manual of your inverter.

Most of these inverters use 2400 baud, 8 data bits, no parity, 1 stop bit and no flow control (often written as 2400 8N1). The form already has these values filled in.

- **Port.** Choose a port from the list: it already uses the stable path when there is one. If your port is not there, type its path, preferably one that starts with `/dev/serial/by-id/`: unlike `/dev/ttyUSB0`, it does not change after a restart or when you plug in another adapter.
- **Virtual machine or container.** Give it access to the adapter: turn on USB passthrough in the virtual machine settings, or add the device to the container (for example with `--device` in Docker). Enter the path as Home Assistant sees it.
- **Home Assistant Core installs.** The user that runs Home Assistant needs access to the port, on most Linux systems by being a member of the `dialout` group. Restart after adding it.
- **One program per port.** Close any monitoring software or other integration that uses the same port.

For development without an inverter, the simulator can provide a virtual serial port, see [tools/inverter_sim/README.md](tools/inverter_sim/README.md).

### Adding the integration

After connecting inverter you need to add `home-assistant-inverter-xpert-king` integration using HACS to your HA. In your HA go to *Main Menu -> HACS -> Integrations*, in top right corner press 3 dots and click to "Custom Repositories". Add repository `https://github.com/astraliens/home-assistant-inverter-xpert-king` and category `Integration`. After this step close modal add repository window and press "Explore & Download Repositories" blue button at the bottom right corner of screen and search for `Inverter Axpert King` integration. Press on it and in right bottom corner of screen press "Download" button. 
After this you can simply add it like regular integration: choose **Network gateway** and specify IP and port of gateway where inverter connected, or choose **Serial port**, pick the port and check the settings. The connection is tested before it is saved, so the inverter must be on and answering. In several seconds integration get data from inverter, create all found sensors and will update them constantly.

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=astraliens&repository=home-assistant-inverter-xpert-king&category=integration)

### Connector pinout

For those, who lost cable or connecting inverter directly to device serial port pinout of connectors shown on photo:
![rs232_db9_pinout](https://raw.githubusercontent.com/astraliens/home-assistant-inverter-xpert-king/main/images/rs232_db9_pinout.png)

### Switching between TCP and serial

An existing entry can be moved from a gateway to a serial port and back without removing it: open the integration under *Settings -> Devices & services*, choose **Reconfigure** in the menu of the entry and pick the new connection type. Entities and history are kept.

- New settings are tested first. If the test fails, the entry stays as it was.
- The same inverter has to answer. If it has no serial number, you are asked to confirm that it is the same unit.
- If *Repairs* shows an unresolved problem for this inverter, only a network gateway can be used until you fix it.

### Troubleshooting

| Message | What to do |
|---------|------------|
| Could not connect. Check the connection settings. | Check the host and port, and that the TCP server on the gateway is running and accepts another client. For a serial port, check the adapter and its driver. |
| No device with this name was found on the network. Check the name or enter an IP address. | Check the spelling of the name or use the IP address. |
| The gateway did not respond. Check that it is turned on and that the address is correct. | Check that the gateway is powered and that Home Assistant can reach it over the network. |
| The connection was opened, but the inverter did not answer correctly. Check that the inverter is turned on, the cable is plugged in and the baud rate is right. | Turn the inverter on, check the cable and make sure the gateway or serial port uses 2400 8N1. |
| No serial ports were found on the Home Assistant server. Plug in the adapter and open this form again, or type the port path. | Plug in the adapter. If Home Assistant runs in a virtual machine or container, pass the adapter through to it. |
| This port was not found. Check that the adapter is plugged in and the path is correct. | Plug in the adapter and check the path. In a virtual machine or container, check that the adapter is passed through. |
| Another program is using this port. Close it and try again. | Stop the other program that uses the port. |
| Another inverter in this integration already uses this port. To change its settings, choose "Reconfigure" for that inverter. | Choose **Reconfigure** for the inverter that already uses the port. |
| Home Assistant has no permission to open this port. | Give the Home Assistant user access to the port (`dialout` group), or give the container access to the device. |
| The port does not support these settings. Try 2400, no parity, 1 stop bit, no flow control. | Go back to 2400 8N1 without flow control. |
| This baud rate is too low: the data would not arrive in time. Choose a higher one. | Set the baud rate your inverter uses, normally 2400. |
| Enter the path of a port on the Home Assistant server, for example /dev/ttyUSB0. Network addresses are not supported here. | Enter a device path. To use a network gateway, choose **Network gateway**. |
| A different inverter answered here. If you want to add it, use "Add entry". | Check that the connection leads to the right inverter, or add the other one as a new entry. |
| The inverter answered, but its serial number could not be read. Try again. | Press **Submit** again. |
| This inverter is already added. To change its connection, choose "Reconfigure" for it. | Choose **Reconfigure** for the existing inverter. You also see this when the gateway address is already in use. |

## Integration screenshots

| ![image](https://raw.githubusercontent.com/astraliens/home-assistant-inverter-xpert-king/main/images/integration_inverter_config.png) | ![image](https://raw.githubusercontent.com/astraliens/home-assistant-inverter-xpert-king/main/images/integration_inverter_diag.png) | ![image](https://raw.githubusercontent.com/astraliens/home-assistant-inverter-xpert-king/main/images/integration_inverter_sensors.png) |
| :-----------------------------------------------------------------------------------------------------------------------------------: | :---------------------------------------------------------------------------------------------------------------------------------: | :------------------------------------------------------------------------------------------------------------------------------------: |

## Date and Time sync

This integration can sync your inverter date and time, but keep in mind that it will set date and time received from HA server, so before sync ensure you HA server date and time actual.

## Energy consumption monitoring

You can add `Total energy all time` sensor to your energy consumption monitoring to calculate your spents

## Donations

You can say thanks by donating for buying pizza at:

<a href="https://www.buymeacoffee.com/astraliens" target="_blank"><img src="https://cdn.buymeacoffee.com/buttons/default-orange.png" alt="Buy Me A Pizza" height="41" width="174"></a>
