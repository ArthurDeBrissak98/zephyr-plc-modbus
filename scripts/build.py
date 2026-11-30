#!/usr/bin/env python3
import subprocess
import sys
import argparse
import shutil
from pathlib import Path

APP_DIR = "app"
BUILD_DIR = Path(APP_DIR) / "build"

def build():
    """Build the Zephyr application using west"""
    try:
        subprocess.run(["west", "build", "-p", "always", "-b", "qemu_riscv64", APP_DIR], check=True)
        print("Build completed successfully")
    except subprocess.CalledProcessError as e:
        print(f"Build failed: {e}")
        sys.exit(1)

def run():
    """Run the application in QEMU"""
    try:
        subprocess.run(["west", "build", "-t", "run"], check=True, cwd=APP_DIR)
    except subprocess.CalledProcessError as e:
        print(f"Run failed: {e}")
        sys.exit(1)

def clean():
    """Clean the build directory"""
    if BUILD_DIR.exists():
        shutil.rmtree(BUILD_DIR)
        print("Build directory removed")
    else:
        print("Build directory does not exist")

def main():
    parser = argparse.ArgumentParser(description="Zephyr build helper script")
    parser.add_argument("command", choices=["build", "run", "clean"], 
                        help="Command to execute: build, run, or clean")
    
    args = parser.parse_args()
    
    if args.command == "build":
        build()
    elif args.command == "run":
        run()
    elif args.command == "clean":
        clean()

if __name__ == "__main__":
    main()