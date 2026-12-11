#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""CLI wrapper for Inovance AutoShop native static auditor."""

from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from autoshop_writer.auditor import main

if __name__ == "__main__":
    raise SystemExit(main())
