ARG BASE
FROM ${BASE}
ARG BASE_ID
LABEL org.autoeval.parent-image=$BASE_ID
ARG TASKS
RUN test "${TASKS#/}" != "$TASKS" && mkdir -p /data/deep-swe && ln -s "$TASKS" /data/deep-swe/tasks
COPY --chmod=755 docker /opt/autoeval-r13/bin/docker
ENV PATH="/opt/autoeval-r13/bin:${PATH}"
