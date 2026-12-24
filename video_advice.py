"""What to change outside the program, from the stream and the link (S7 V1); Ukrainian one-liners with the
section of docs/weak_link_setup.md. Works for any camera: only what video_stats measured.

    stream_warnings(stream, packets, link_kbps=None) -> [Warning(code, text)]
    link_estimate_kbps(received_kbps, rtp_loss)      -> what the link carried, or None

Rules (docs/weak_link_setup.md, section 1; thresholds are the guide's numbers):
- gop:        key frame interval > GOP_MAX_S (1.5 s, the limit): after a loss the picture recovers only at the next
              one; the advice is 1 s (16 frames at 16 fps, S12 B7);
- iframe:     key frame > IFRAME_MAX_PACKETS (~20 RTP packets): at 10 % loss it arrives whole only 0.9**n of the time;
- bitrate:    above the guide's range (500) and above half of what the link carried (when known), else above
              BITRATE_MAX_KBPS; never advised below the guide's 250 kbit/s;
- bframes:    B-frames add delay;
- h265:       H.265 recovers worse after a loss than H.264;
- resolution: more pixels than driving needs (above 640x360, the guide's value).
"""
import dataclasses

GUIDE = 'docs/weak_link_setup.md'
GOP_MAX_S = 1.5
IFRAME_MAX_PACKETS = 20
BITRATE_MAX_KBPS = 1000.0            # without a link measurement: the guide recommends 250-500
GUIDE_KBPS = (250.0, 500.0)          # the guide's range for a weak link (section 1)
LINK_SHARE = 0.5                     # all cameras together <= half of what the link carries (guide, section 4)
MAX_PIXELS = 640 * 360           # the guide: 640x360 (or less) for driving
CONGESTION_LOSS = 0.02               # below this the loss tells nothing about the link's capacity
RTP_PAYLOAD_BYTES = 1400


@dataclasses.dataclass(frozen=True)
class Warning:
    code: str
    text: str


def _section(n):
    return '{}, розділ {}'.format(GUIDE, n)


def rtp_loss_ratio(missed, received_bytes):
    """Lost RTP packets / all sent, with the received packets estimated from the bytes (~1400 a packet)."""
    received = received_bytes / float(RTP_PAYLOAD_BYTES)
    total = received + missed
    return missed / total if total > 0 else 0.0


def link_estimate_kbps(received_kbps, rtp_loss):
    """What the link delivered while it was losing packets: the received bitrate itself (received bytes already
    leave the lost packets out), a rough upper estimate of its capacity for video; None when there was no loss
    to judge by. A bandwidth test measures it better."""
    if received_kbps is None or rtp_loss is None or rtp_loss < CONGESTION_LOSS:
        return None
    return float(received_kbps)


def stream_warnings(stream, packets, link_kbps=None):
    stream, packets = stream or {}, packets or {}
    out = []
    gop = packets.get('gop_s')
    if gop is not None and gop > GOP_MAX_S:
        fps = packets.get('fps_in')
        frames = ('{0:.0f} кадрів при {0:.0f} кадр/с'.format(fps) if fps else 'кількість кадрів = частота кадрів')
        out.append(Warning('gop', 'ключовий кадр раз на {:.1f} с (GOP): після втрати картинка відновиться лише з '
                                  'наступним; виставте інтервал ключових кадрів раз на 1 с ({}), не рідше ніж раз '
                                  'на {:g} с — {}.'.format(gop, frames, GOP_MAX_S, _section(1))))
    n = packets.get('iframe_packets')
    if n is not None and n > IFRAME_MAX_PACKETS:
        out.append(Warning('iframe', 'ключовий кадр {:.0f} КБ ≈ {} пакетів: при 10 % втрат цілим доходить {:.0%} '
                                     'з них; зменшіть роздільну здатність і бітрейт, вимкніть H.264+/Smart Codec — {}.'
                           .format(packets.get('iframe_kb') or 0, n, 0.9 ** n, _section(1))))
    bitrate = packets.get('bitrate_kbps')
    if bitrate is not None:
        if link_kbps:
            limit = max(GUIDE_KBPS[0], link_kbps * LINK_SHARE)
            if bitrate > max(limit, GUIDE_KBPS[1]):
                out.append(Warning('bitrate', "відео {:.1f} Мбіт/с, зв'язок тримає ≈{:.1f} Мбіт/с: зменшіть бітрейт "
                                              'до {:.0f} кбіт/с (CBR) — {}.'.format(
                                                  bitrate / 1000.0, link_kbps / 1000.0, limit, _section(1))))
        elif bitrate > BITRATE_MAX_KBPS:
            out.append(Warning('bitrate', "бітрейт {:.0f} кбіт/с: для слабкого зв'язку 250–500 кбіт/с CBR — {}."
                               .format(bitrate, _section(1))))
    if packets.get('b_frames'):
        out.append(Warning('bframes', 'потік має B-кадри: вони додають затримку; вимкніть їх — {}.'.format(_section(1))))
    codec = str(stream.get('codec') or '').lower()
    if codec in ('hevc', 'h265'):
        out.append(Warning('h265', 'кодек H.265: після втрат відновлюється гірше; оберіть H.264 — {}.'
                           .format(_section(1))))
    width, height = stream.get('width'), stream.get('height')
    if width and height and width * height > MAX_PIXELS:
        out.append(Warning('resolution', 'роздільна здатність {}x{} більша, ніж треба для водіння: 640×360 — {}.'
                           .format(width, height, _section(1))))
    return out
