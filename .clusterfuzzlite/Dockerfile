# ClusterFuzzLite build image for the fuzz targets in fuzz/.
# The base image is pinned by digest (OpenSSF Scorecard: Pinned-Dependencies);
# Dependabot's docker ecosystem keeps it current.
FROM gcr.io/oss-fuzz-base/base-builder-python:v1@sha256:082662bb4b0e1e1335bf1856ee2cfeee2198b1bf6f9314b534495f535f354726
COPY . $SRC/dagwick
WORKDIR $SRC/dagwick
COPY .clusterfuzzlite/build.sh $SRC/
