# ClusterFuzzLite build image for the fuzz targets in fuzz/.
# The base image is pinned by digest (OpenSSF Scorecard: Pinned-Dependencies);
# Dependabot's docker ecosystem keeps it current.
FROM gcr.io/oss-fuzz-base/base-builder-python:v1@sha256:0a8320abad554f96ef9101c8bb4d084c64ce65102309a873567ce19a4bc2675f
COPY . $SRC/dagwick
WORKDIR $SRC/dagwick
COPY .clusterfuzzlite/build.sh $SRC/
