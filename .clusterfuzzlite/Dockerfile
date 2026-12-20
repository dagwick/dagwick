# ClusterFuzzLite build image for the fuzz targets in fuzz/.
# The base image is pinned by digest (OpenSSF Scorecard: Pinned-Dependencies);
# Dependabot's docker ecosystem keeps it current.
FROM gcr.io/oss-fuzz-base/base-builder-python:v1@sha256:62215c08c04ea0ecbcde2fce8ec7f841953914a6213d7c424613d94352f06195
COPY . $SRC/dagwick
WORKDIR $SRC/dagwick
COPY .clusterfuzzlite/build.sh $SRC/
