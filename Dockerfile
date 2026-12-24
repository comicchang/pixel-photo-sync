FROM python:3.12-slim-trixie

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

RUN apt-get update && apt-get install -y --no-install-recommends \
      adb \
      git \
      libimage-exiftool-perl \
      tzdata \
      ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Pin PetrVys/MotionPhoto2 to verified commit; install only headless Muxer deps (no Gooey/wxPython)
ARG MOTIONPHOTO2_COMMIT=ff46699215f1071ada579140d73994a4be29a399
RUN git clone https://github.com/PetrVys/MotionPhoto2.git /opt/motionphoto2 \
    && cd /opt/motionphoto2 \
    && git checkout "${MOTIONPHOTO2_COMMIT}" \
    && rm -rf /opt/motionphoto2/.git

RUN pip install --no-cache-dir lxml==5.3.1 PyExifTool==0.5.6

WORKDIR /app
COPY app /app/app
COPY tests /app/tests

RUN printf "#!/bin/sh\nexec python3 -m app.cli \"\$@\"\n" >/usr/local/bin/pixel-sync \
    && chmod +x /usr/local/bin/pixel-sync

ENTRYPOINT ["python3", "-m", "app.dispatcher"]
