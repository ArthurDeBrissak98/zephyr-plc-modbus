#!/usr/bin/env python3
import subprocess
import sys
import argparse
import shutil
import time
from pathlib import Path

APP_DIR = "app"
BUILD_DIR = Path(APP_DIR) / "build"
BOARD = "native_sim"  # Changed from qemu_riscv64 to native_sim

def build():
    """Build the Zephyr application using west"""
    try:
        subprocess.run(["west", "build", "-p", "always", "-b", BOARD, APP_DIR], check=True)
        print(f"Build for {BOARD} completed successfully")
    except subprocess.CalledProcessError as e:
        print(f"Build failed: {e}")
        sys.exit(1)

def run():
    """Run the application in native simulator"""
    try:
        # First, make sure the app is built
        if not BUILD_DIR.exists():
            print("Application not built. Building first...")
            build()
        
        print(f"Running {BOARD} application...")
        print("Modbus TCP server will start on 127.0.0.1:502")
        print("Press Ctrl+C to stop")
        
        # Run the application
        subprocess.run([str(BUILD_DIR / "zephyr" / "zephyr.exe")], check=True)
    except subprocess.CalledProcessError as e:
        print(f"Run failed: {e}")
        sys.exit(1)
    except KeyboardInterrupt:
        print("\nApplication stopped by user")

def test():
    """Test the Modbus server with a Python client"""
    try:
        import pymodbus
        print("pymodbus is available")
    except ImportError:
        print("Installing pymodbus...")
        subprocess.run([sys.executable, "-m", "pip", "install", "pymodbus"], check=True)
    
    # Create a test script
    test_script = """
from pymodbus.client import ModbusTcpClient
import time

def test_modbus():
    print("Testing Modbus TCP connection...")
    client = ModbusTcpClient('127.0.0.1', port=502)
    
    try:
        print("Connecting to Modbus server...")
        connection = client.connect()
        if not connection:
            print("Connection failed")
            return False
        
        print("Reading holding registers...")
        result = client.read_holding_registers(address=0, count=3)
        print(f"Holdings: {result.registers}")
        
        print("Sending START command...")
        client.write_register(address=5, value=1)
        
        time.sleep(2)
        
        print("Reading state...")
        result = client.read_holding_registers(address=2, count=1)
        print(f"State after START: {result.registers}")
        
        return True
    except Exception as e:
        print(f"Error: {e}")
        return False
    finally:
        client.close()

if __name__ == "__main__":
    test_modbus()
"""
    
    test_file = BUILD_DIR / "test_modbus.py"
    test_file.write_text(test_script)
    
    print(f"Test script created at {test_file}")
    print("Note: Run the application first in another terminal with 'python scripts/build.py run'")
    print("Then run this test with 'python {}'".format(test_file))

def clean():
    """Clean the build directory"""
    if BUILD_DIR.exists():
        shutil.rmtree(BUILD_DIR)
        print("Build directory removed")
    else:
        print("Build directory does not exist")

def main():
    parser = argparse.ArgumentParser(description="Zephyr build helper script")
    parser.add_argument("command", choices=["build", "run", "test", "clean"], 
                        help="Command to execute: build, run, test, or clean")
    
    args = parser.parse_args()
    
    if args.command == "build":
        build()
    elif args.command == "run":
        run()
    elif args.command == "test":
        test()
    elif args.command == "clean":
        clean()

if __name__ == "__main__":
    main()