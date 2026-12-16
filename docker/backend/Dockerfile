FROM python:3.14-slim

WORKDIR /app

RUN pip install --no-cache-dir uv

# 先只拷贝依赖声明，利用镜像层缓存
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

COPY main.py ./
COPY app ./app
COPY conf ./conf
COPY prompts ./prompts

ENV PATH="/app/.venv/bin:$PATH"

EXPOSE 8000

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
