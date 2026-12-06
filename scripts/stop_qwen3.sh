#!/bin/bash

if pgrep -f "vllm serve.*Qwen3-Next-80B" > /dev/null; then
    echo "Stopping the vLLM service..."
    pkill -f "vllm serve.*Qwen3-Next-80B"
    sleep 2
    if pgrep -f "vllm serve.*Qwen3-Next-80B" > /dev/null; then
        echo "Force killing..."
        pkill -9 -f "vllm serve.*Qwen3-Next-80B"
    fi
    echo "Service stopped"
else
    echo "vLLM service not running"
fi
