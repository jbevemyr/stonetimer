#!/usr/bin/env python3
"""
StoneTimer Sensor Daemon
Runs on Pi Zero 2 W at the tee line and the far hog line.
Monitors the light sensor and sends timestamps over UDP.
"""

import socket
import time
import json
import yaml
import logging
import queue
import signal
import sys
import threading
from pathlib import Path
from typing import Optional

# Try importing gpiozero
try:
    from gpiozero import Button
    from gpiozero.pins.lgpio import LGPIOFactory
    from gpiozero import Device
    Device.pin_factory = LGPIOFactory()
    GPIO_AVAILABLE = True
except ImportError:
    GPIO_AVAILABLE = False
    print("WARNING: gpiozero not available, running in simulation mode")

# Config path
CONFIG_PATH = Path(__file__).parent.parent / "config.yaml"

# Logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger('stonetimer-sensor')


class SensorDaemon:
    """Main sensor daemon class for remote timing sensors.
    
    Runs on Pi Zero 2 W units at the tee line and far hog line.
    
    Responsibilities:
    - Monitor GPIO pin for laser trip sensor (LM393)
    - Capture high-precision timestamp (nanoseconds) on trigger
    - Send trigger event to server via UDP, repeated a few times since a
      single datagram can get lost on Wi-Fi (the server drops duplicates)
    - Send periodic heartbeats so the server can show liveness and check
      that this unit's clock is in sync
    - Report beam state (blocked/clear) for the alignment screen
    
    The sensor runs continuously and sends triggers regardless of server state.
    The server decides whether to act on incoming triggers based on its state.
    """
    
    def __init__(self, config_path: Path = CONFIG_PATH):
        self.config = self._load_config(config_path)
        self.device_id = self.config['device_id']  # "tee" or "hog_far"
        self.running = True
        self.sensor_button = None  # gpiozero Button for the sensor
        self._heartbeat_thread: Optional[threading.Thread] = None
        
        # UDP socket
        self.udp_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.server_address = (
            self.config['server']['host'],
            self.config['server']['port']
        )

        # Heartbeat interval (seconds). Allows the server UI to show which sensors are alive.
        self.heartbeat_interval_s = float(self.config.get('server', {}).get('heartbeat_interval_s', 5.0))
        
        # Each trigger is sent trigger_repeats times in total, spaced by
        # trigger_repeat_interval_ms. The first one is sent immediately.
        server_cfg = self.config.get('server', {})
        self.trigger_repeats = max(1, int(server_cfg.get('trigger_repeats', 3)))
        self.trigger_repeat_interval_s = max(0.0, float(server_cfg.get('trigger_repeat_interval_ms', 20))) / 1000.0
        self._resend_queue: queue.Queue = queue.Queue()
        self._resend_thread: Optional[threading.Thread] = None

        logger.info(f"Sensor: {self.device_id}")
        logger.info(f"Server: {self.server_address}")
        logger.info(f"Heartbeat interval: {self.heartbeat_interval_s:.1f}s")
        
    def _load_config(self, config_path: Path) -> dict:
        """Load configuration from YAML file."""
        if not config_path.exists():
            raise FileNotFoundError(f"Config file missing: {config_path}")
        
        with open(config_path, 'r') as f:
            return yaml.safe_load(f)
    
    def _setup_gpio(self):
        """Configure GPIO for the light sensor."""
        if not GPIO_AVAILABLE:
            logger.warning("GPIO not available - running in simulation mode")
            return
        
        try:
            pin = self.config['gpio']['sensor_pin']
            debounce_s = self.config['gpio']['debounce_ms'] / 1000.0
            
            self.sensor_button = Button(
                pin,
                pull_up=True,
                bounce_time=debounce_s
            )
            self.sensor_button.when_pressed = self._sensor_triggered
            self.sensor_button.when_released = self._beam_restored
            
            logger.info(f"GPIO {pin} configured with debounce {debounce_s*1000:.0f}ms")
            
        except Exception as e:
            logger.error(f"GPIO error: {e}")
            logger.warning("Continuing without GPIO")
    
    def _sensor_triggered(self):
        """Callback when the sensor triggers (laser beam breaks)."""
        # Capture timestamp immediately
        trigger_time = time.time_ns()
        
        logger.info(f"TRIGGER! {self.device_id}")
        
        # Send via UDP - server decides whether to act on it
        payload = {
            'type': 'trigger',
            'device_id': self.device_id,
            'timestamp_ns': trigger_time
        }
        
        data = json.dumps(payload).encode('utf-8')
        self._send(data)
        if self.trigger_repeats > 1:
            self._resend_queue.put(data)

    def _beam_restored(self):
        """Callback when the beam hits the sensor again.

        Not used for timing; lets the server show live beam state, which is what
        you look at when aligning a laser.
        """
        payload = {
            'type': 'beam',
            'device_id': self.device_id,
            'blocked': False,
            'timestamp_ns': time.time_ns()
        }
        self._send(json.dumps(payload).encode('utf-8'))

    def _beam_blocked(self) -> Optional[bool]:
        if self.sensor_button is None:
            return None
        try:
            return bool(self.sensor_button.is_pressed)
        except Exception:
            return None

    def _send(self, data: bytes) -> None:
        try:
            self.udp_socket.sendto(data, self.server_address)
        except Exception as e:
            logger.error(f"Could not send UDP: {e}")

    def _resend_loop(self):
        """Resend triggers off the GPIO callback thread.

        The payload (including its timestamp) is identical each time, so the
        server recognises the copies as the same trigger.
        """
        while self.running:
            try:
                data = self._resend_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            for _ in range(self.trigger_repeats - 1):
                time.sleep(self.trigger_repeat_interval_s)
                self._send(data)

    def _send_heartbeat(self):
        """Send periodic heartbeats to the server."""
        # Send one immediately on startup.
        next_send = 0.0
        while self.running:
            now = time.time()
            if now >= next_send:
                payload = {
                    'type': 'heartbeat',
                    'device_id': self.device_id,
                    'timestamp_ns': time.time_ns(),
                    # Current beam state, in case a 'beam'/'trigger' message was lost
                    'beam_blocked': self._beam_blocked()
                }
                self._send(json.dumps(payload).encode('utf-8'))
                next_send = now + self.heartbeat_interval_s
            time.sleep(0.2)
    
    def _signal_handler(self, signum, frame):
        """Handle shutdown signals."""
        logger.info("Shutting down...")
        self.running = False
        self.udp_socket.close()
        # gpiozero cleans up after itself
        sys.exit(0)
    
    def run(self):
        """Start the sensor daemon."""
        signal.signal(signal.SIGINT, self._signal_handler)
        signal.signal(signal.SIGTERM, self._signal_handler)
        
        self._setup_gpio()
        
        logger.info("Sensor daemon started - sending triggers to server")

        # Heartbeat thread (daemon so process can exit cleanly)
        self._heartbeat_thread = threading.Thread(target=self._send_heartbeat, daemon=True)
        self._heartbeat_thread.start()
        
        self._resend_thread = threading.Thread(target=self._resend_loop, daemon=True)
        self._resend_thread.start()

        # Keep the process alive
        while self.running:
            time.sleep(1)


def main():
    daemon = SensorDaemon()
    daemon.run()


if __name__ == '__main__':
    main()
