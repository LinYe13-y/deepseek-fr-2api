"""Vercel Serverless 入口 — 暴露 FastAPI app 给 Vercel ASGI runtime"""
import os, sys

# 将项目根目录加入 sys.path，确保 main 模块可以被导入
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from main import app
