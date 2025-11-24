"""
Vercel serverless function entry point for DWGC Hub
This wraps the Flask application for Vercel deployment
"""
import sys
import os

# Add parent directory to path so we can import Tool
parent_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if parent_dir not in sys.path:
    sys.path.insert(0, parent_dir)

# Import the Flask app from Tool.py
from Tool import app

# Vercel Python runtime expects 'handler' function
# This is the WSGI application that Vercel will call
handler = app

