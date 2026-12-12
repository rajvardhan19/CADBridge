# CADBridge + ODA File Converter.
#
# The ODA File Converter is free but licensed by the Open Design Alliance; download the
# Linux x64 .deb yourself from https://www.opendesign.com/guestfiles/oda_file_converter
# (accepting their license), put it in ./vendor/, then:
#
#   docker build -t cadbridge .
#   docker build -t cadbridge:oda -f docker/oda.Dockerfile .
#
# ODA's Linux build is a Qt application. CADBridge sets QT_QPA_PLATFORM=offscreen for it;
# the wrapper below also runs it under a virtual X display (xvfb) for versions that need one.
# NOTE: this file was written for the CADBridge README and has not been tested with a real
# ODA package; check the package name and its dependencies for your ODA version.

FROM cadbridge:latest
USER root
COPY vendor/ODAFileConverter*.deb /tmp/oda/
RUN apt-get update \
 && apt-get install -y --no-install-recommends xvfb xauth /tmp/oda/ODAFileConverter*.deb \
 && rm -rf /var/lib/apt/lists/* /tmp/oda \
 && printf '#!/bin/sh\nexec xvfb-run -a ODAFileConverter "$@"\n' > /usr/local/bin/oda-headless \
 && chmod 0755 /usr/local/bin/oda-headless
ENV DWG_CONVERTER=oda \
    ODA_CONVERTER_PATH=/usr/local/bin/oda-headless
USER 10001:10001
