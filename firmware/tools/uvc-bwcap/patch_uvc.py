# ROV: add uvcvideo.bandwidth_cap / bandwidth_cap_h264 (bytes per (micro)frame).
# Many UVC cameras request far more isochronous bandwidth than their
# compressed streams use, which exhausts the host controller's periodic
# budget (e.g. the uPD720201 shares one HS budget across all its ports).
import sys
d = sys.argv[1]
def edit(path, old, new):
    s = open(path).read()
    if s.count(old) != 1:
        sys.exit(f"{path}: anchor not found exactly once:\n{old}")
    open(path, "w").write(s.replace(old, new))

edit(f"{d}/uvc_driver.c",
"""static unsigned int uvc_quirks_param = -1;
""",
"""static unsigned int uvc_quirks_param = -1;
unsigned int uvc_bandwidth_cap_param;
unsigned int uvc_bandwidth_cap_h264_param;
""")
edit(f"{d}/uvc_driver.c",
"""MODULE_PARM_DESC(timeout, "Streaming control requests timeout");
""",
"""MODULE_PARM_DESC(timeout, "Streaming control requests timeout");
module_param_named(bandwidth_cap, uvc_bandwidth_cap_param, uint, 0644);
MODULE_PARM_DESC(bandwidth_cap,
		 "Max isochronous payload per (micro)frame a stream may reserve, in bytes (0 = as requested by the device)");
module_param_named(bandwidth_cap_h264, uvc_bandwidth_cap_h264_param, uint, 0644);
MODULE_PARM_DESC(bandwidth_cap_h264,
		 "bandwidth_cap for H.264 streams, overrides bandwidth_cap (0 = use bandwidth_cap)");
""")
edit(f"{d}/uvcvideo.h",
"""extern unsigned int uvc_timeout_param;
""",
"""extern unsigned int uvc_timeout_param;
extern unsigned int uvc_bandwidth_cap_param;
extern unsigned int uvc_bandwidth_cap_h264_param;
""")
edit(f"{d}/uvc_video.c",
"""	if (stream->intf->num_altsetting > 1 &&
	    ctrl->dwMaxPayloadTransferSize > stream->maxpsize) {""",
"""	/*
	 * ROV patch: cap the bandwidth the stream reserves. The alternate
	 * setting is then the smallest one covering the cap. The device must
	 * still fit its stream into it, or frames are lost.
	 */
	if (stream->intf->num_altsetting > 1) {
		u32 cap = uvc_bandwidth_cap_param;

		if (format->fcc == V4L2_PIX_FMT_H264 && uvc_bandwidth_cap_h264_param)
			cap = uvc_bandwidth_cap_h264_param;
		if (cap && ctrl->dwMaxPayloadTransferSize > cap) {
			dev_info_ratelimited(&stream->intf->dev,
					     "Capping max payload transfer size %u to %u (bandwidth_cap)\\n",
					     ctrl->dwMaxPayloadTransferSize, cap);
			ctrl->dwMaxPayloadTransferSize = cap;
		}
	}

	if (stream->intf->num_altsetting > 1 &&
	    ctrl->dwMaxPayloadTransferSize > stream->maxpsize) {""")
print("patched", d)
