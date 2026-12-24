# Throwaway fixture for the ci.yml docker-untagged-push job: the smallest
# possible build input. FROM scratch with only a LABEL produces no layers and
# runs nothing, so the two-platform build needs no QEMU. The content is
# irrelevant; the job exercises the push-by-digest export and the imagetools
# create flow.
FROM scratch
LABEL org.opencontainers.image.check="untagged push-by-digest regression gate"
