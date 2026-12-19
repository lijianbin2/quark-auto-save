# 夸克自动转存（官方 Skill / 开放平台 OAuth 版）镜像
FROM python:3.13-alpine

ARG BUILD_SHA
ARG BUILD_TAG
ENV BUILD_SHA=$BUILD_SHA
ENV BUILD_TAG=$BUILD_TAG

WORKDIR /app

# 先装依赖，利用 Docker 层缓存
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r requirements.txt && \
    echo "{\"BUILD_SHA\":\"$BUILD_SHA\", \"BUILD_TAG\":\"$BUILD_TAG\"}" > /app/build.json

# 复制干净代码：插件、SDK、搜索、本地测试目录均由 .dockerignore 排除，
# 镜像里不再有任何原作者遗留文件
COPY . /app

ENV TZ="Asia/Shanghai"
EXPOSE 5005

CMD ["python", "./app/run.py"]
