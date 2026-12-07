FROM docker.io/vllm/vllm-openai:v0.28.0@sha256:61fc8a896b0a4fbbbdc063bc4b0dbc25ce98e02b5050c24aeb7830ac02039b14
# Explicit compatibility candidate for MIG. Keep the base Python environment intact.
RUN env -u UV_OVERRIDE uv pip install --no-cache --target /opt/sahaya-nccl \
      --no-deps nvidia-nccl-cu13==2.32.3 && \
    test -s /opt/sahaya-nccl/nvidia/nccl/lib/libnccl.so.2
ENV LD_PRELOAD=/opt/sahaya-nccl/nvidia/nccl/lib/libnccl.so.2 \
    VLLM_NCCL_SO_PATH=/opt/sahaya-nccl/nvidia/nccl/lib/libnccl.so.2
