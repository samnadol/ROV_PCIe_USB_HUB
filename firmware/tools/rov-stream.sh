#!/bin/sh
# Low-latency camera stream: V4L2 camera -> RTP over UDP -> topside.
#
#   sh rov-stream.sh <topside-ip> [port] [device] [WxH] [fps] [mode]
#
#   topside-ip  where to send (unicast IP, or a broadcast address)
#   port        UDP port                        (default 5600, QGroundControl's)
#   device      /dev/videoN, or "test" for a test pattern (no camera needed)
#   WxH         resolution                      (default 1280x720)
#   fps         frame rate                      (default 30)
#   mode        auto | h264 | mjpeg | encode     (default auto)
#
# auto picks, in order of preference:
#   h264   camera outputs H.264  -> passed through untouched (lowest CPU, lowest
#          bandwidth, QGroundControl-compatible)
#   mjpeg  camera outputs MJPEG  -> passed through untouched (lowest latency,
#          ~5-10x the bandwidth of H.264)
#   encode raw-only camera       -> x264 ultrafast/zerolatency on the CPU (the
#          Pi 5 has no hardware H.264 encoder)
# Nothing is buffered on the Pi: no queues, sink sync=false.
# Prints the matching receive command for the topside machine, then runs
# until killed (Ctrl-C).
set -eu

HOST=${1:?usage: $0 <topside-ip> [port] [device] [WxH] [fps] [auto|h264|mjpeg|encode]}
PORT=${2:-5600}
DEV=${3:-/dev/video0}
RES=${4:-1280x720}
FPS=${5:-30}
MODE=${6:-auto}
W=${RES%x*}; H=${RES#*x}
KBPS=${KBPS:-4000}          # bitrate for encode mode

command -v gst-launch-1.0 >/dev/null || {
	echo "gst-launch-1.0 missing: Alpine: sh install-alpine.sh;"
	echo "Ubuntu: apt install gstreamer1.0-tools gstreamer1.0-plugins-{base,good,bad,ugly}"
	exit 1; }

if [ "$DEV" = test ]; then
	SRC="videotestsrc is-live=true pattern=ball"
	[ "$MODE" = auto ] && MODE=mjpeg
	TEST=1
else
	TEST=0
	# camera may enumerate late at boot
	i=0; while [ ! -e "$DEV" ] && [ $i -lt 30 ]; do sleep 1; i=$((i+1)); done
	[ -e "$DEV" ] || { echo "$DEV not found (v4l2-ctl --list-devices)"; exit 1; }
	SRC="v4l2src device=$DEV do-timestamp=true"
	if [ "$MODE" = auto ]; then
		FMTS=$(v4l2-ctl -d "$DEV" --list-formats 2>/dev/null || true)
		case $FMTS in
		*"'H264'"*) MODE=h264;;
		*"'MJPG'"*) MODE=mjpeg;;
		*) MODE=encode;;
		esac
	fi
fi

SINK="udpsink host=$HOST port=$PORT sync=false async=false"
case $MODE in
h264)
	[ $TEST = 1 ] && { echo "test pattern supports mjpeg/encode only"; exit 1; }
	PIPE="$SRC ! video/x-h264,width=$W,height=$H,framerate=$FPS/1 ! h264parse config-interval=-1 ! rtph264pay pt=96 config-interval=-1 mtu=1400 ! $SINK"
	RX="rtph264depay ! avdec_h264"; ENC=H264; PT=96;;
mjpeg)
	if [ $TEST = 1 ]; then
		# RTP/JPEG (RFC 2435) only carries 4:2:0 / 4:2:2, so force I420
		SRC="$SRC ! video/x-raw,format=I420,width=$W,height=$H,framerate=$FPS/1 ! jpegenc quality=80"
	else
		SRC="$SRC ! image/jpeg,width=$W,height=$H,framerate=$FPS/1"
	fi
	PIPE="$SRC ! rtpjpegpay pt=26 mtu=1400 ! $SINK"
	RX="rtpjpegdepay ! jpegdec"; ENC=JPEG; PT=26;;
encode)
	PIPE="$SRC ! video/x-raw,width=$W,height=$H,framerate=$FPS/1 ! videoconvert ! x264enc tune=zerolatency speed-preset=ultrafast bitrate=$KBPS key-int-max=$FPS ! video/x-h264,profile=baseline ! rtph264pay pt=96 config-interval=-1 mtu=1400 ! $SINK"
	RX="rtph264depay ! avdec_h264"; ENC=H264; PT=96;;
*) echo "unknown mode $MODE"; exit 1;;
esac

echo "mode=$MODE  $DEV ${W}x${H}@${FPS} -> udp://$HOST:$PORT"
echo
echo "Topside receive command:"
echo "  gst-launch-1.0 udpsrc port=$PORT caps=\"application/x-rtp,media=video,clock-rate=90000,encoding-name=$ENC,payload=$PT\" ! rtpjitterbuffer latency=0 drop-on-latency=true ! $RX ! videoconvert ! autovideosink sync=false"
[ $ENC = H264 ] && echo "  or QGroundControl: Application Settings > Video > UDP h.264 Video Stream, port $PORT"
echo

# shellcheck disable=SC2086
exec gst-launch-1.0 -q $PIPE
