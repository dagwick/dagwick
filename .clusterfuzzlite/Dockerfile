# ClusterFuzzLite build image for the fuzz targets in fuzz/.
# The base image is pinned by digest (OpenSSF Scorecard: Pinned-Dependencies);
# Dependabot's docker ecosystem keeps it current.
FROM gcr.io/oss-fuzz-base/base-builder-python:v1@sha256:29c5f0e277a3f17bb6f401c046a8f0e232d1fbf87a87e27481d6374c3b242671
COPY . $SRC/dagwick
WORKDIR $SRC/dagwick
COPY .clusterfuzzlite/build.sh $SRC/
