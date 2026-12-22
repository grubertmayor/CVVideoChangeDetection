# CV Video Change Detection

Real-time video change detection system with multiple background subtraction algorithms and object tracking capabilities.

## Features

- **Multiple Background Subtraction Algorithms:**
  - **MOG2** - Gaussian Mixture Model (OpenCV)
  - **GSOC** - Geometric Stable Optical Flow Compensation (OpenCV bgsegm)
  - **SuBSENSE** - Self-Balanced Sensitivity Segmenter (via pybgs)

- **Object Tracking:**
  - **Simple IoU Tracker** - Lightweight IoU-based tracker
  - **OC-SORT** - Object tracking with Kalman filter and velocity consistency

- **Real-time Processing:**
  - RTSP/IP camera support with optimized FFmpeg settings
  - Webcam support
  - Video file processing with pause/resume
  - Frame downscaling for performance (320px, 640px, full resolution)

- **Advanced Features:**
  - ROI/Ignore regions (polygon drawing)
  - Artifact/corrupted frame detection (Laplacian + Gradient)
  - Wind stabilization (ECC)
  - Artifact filtering (prevents false alarms)
  - Configurable blob filtering (area, fill ratio)
  - Object tracking with confirmation logic
  - Alert system with screenshots
  - Video recording with annotations

## Algorithms

### MOG2 (Mixture of Gaussians)
- OpenCV's BackgroundSubtractorMOG2
- Gaussian Mixture Model per pixel
- Shadow detection
- Configurable history, mixtures, variance thresholds

### GSOC (Geometric Stable Optical Flow Compensation)
- OpenCV bgsegm module
- Motion compensation for camera shake
- LBSP (Local SVD Binary Pattern) descriptors
- Blinking suppression
- Configurable noise removal

### SuBSENSE (via pybgs)
- Self-Balanced Sensitivity Segmenter
- LBSP (Local SVD Binary Pattern) + Color
- Self-adaptive background model
- No blur preprocessing required

## Trackers

### Simple IoU Tracker
- IoU-based matching
- IoMin for edge objects
- N/M frame confirmation
- Displacement threshold

### OC-SORT
- Kalman filter with constant velocity model
- Velocity consistency check
- BYTE association for low-confidence detections
- Multiple IoU metrics (IoU, GIoU, CIoU, DIoU, center distance)

## Installation

### Requirements
- Python 3.10+
- OpenCV 4.8+
- PySide6 (Qt6)
- NumPy
- SciPy
- pybgs (for SuBSENSE)

### Quick Start

```bash
# Clone repository
git clone https://github.com/yourusername/CVVideoChangeDetection.git
cd CVVideoChangeDetection

# Install dependencies (recommended: use pixi)
pixi install

# Or with pip (system Python)
pip install opencv-python opencv-contrib-python numpy scipy PySide6
# For SuBSENSE: pip install pybgs (requires compilation)
```

### Using pixi (recommended for SuBSENSE)
```bash
cd bgslibrary
pixi run python ../changedet.py
```

## Usage

### GUI Application
```bash
python changedet.py
```

### Command Line Options
```bash
# Webcam (index 0)
python changedet.py -w 0

# RTSP stream
python changedet.py --rtsp rtsp://user:pass@192.0.2.100:554/stream

# Video file
python changedet.py -i video.mp4

# Video file with output
python changedet.py -i input.mp4 -o output.avi
```

## Configuration

### Algorithm Selection (GUI)
- **MOG2** - Classic, fast, good for static cameras
- **GSOC** - Motion compensation, good for vibrating cameras
- **SuBSENSE** - Best for dynamic scenes, no blur needed

### Tracker Selection
- **Simple** - Fast, IoU-based
- **OC-SORT** - Advanced, handles occlusion better

### Processing Resolution
| Mode | Resolution | Speed | Quality |
|------|------------|-------|---------|
| Fast | 320px | ~15ms/frame | Good |
| Balanced | 640px | ~30ms/frame | Better |
| Quality | Full (0) | ~50-400ms/frame | Best |

### Key Parameters

| Parameter | MOG2 | GSOC | SuBSENSE |
|-----------|------|------|----------|
| History/Samples | 500 | 20 | 20 |
| Learning Rate | -1.0 | -1.0 | Adaptive |
| Threshold | 16.0 | - | - |
| Morph Open/Close | 3/11 | 3/11 | 3/7 |
| Min Area | 10px² | 10px² | 10px² |

## RTSP Optimization

For low-latency RTSP streaming, the following FFmpeg options are configured:

```bash
rtsp_transport=tcp
fflags=nobuffer+discardcorrupt+fastseek+flush_packets+skip_initial_bytes
flags=low_delay
max_delay=200000
probesize=32768
analyzeduration=0
buffer_size=65536
rtsp_flags=prefer_tcp+filter_src
rtp_reorder_queue_size=0
```

## Architecture

```
CVVideoChangeDetection/
├── app.py                 # Main GUI application
├── changedet.py           # CLI entry point
├── frame_processor.py     # Algorithm implementations
├── ocsort.py              # OC-SORT tracker
├── ocsort.py              # OC-SORT implementation
├── libraries/
│   ├── DynamicData.py     # Data structures
│   ├── Image.py           # Image wrapper
│   ├── Pipeline.py        # Processing pipelines
│   ├── utils.py           # Utilities (timer, filters)
│   ├── Pipeline.py        # Pipeline execution
│   └── FilePipeline.py    # File-based pipelines
├── pipelines/
│   ├── mask.pipe.py       # Box drawing
│   ├── background.pipe.py # Background update
│   ├── blobs.pipe.py      # Blob extraction
│   ├── ignore_regions.pipe.py
│   └── stabilization.pipe.py
├── pipelines/ (pipeline files)
├── library/               # Core libraries
├── bgslibrary/            # SuBSENSE pybgs (pixi env)
├── screenshots/           # Alert screenshots
├── tests/                 # Unit tests
├── pixi.toml              # Pixi environment
├── requirements.txt       # Pip dependencies
├── .gitignore
└── README.md
```

## Testing

```bash
# Run all tests
python -m unittest tests.test_frame_processor tests.test_source_selection -v

# Or with pytest
pytest tests/ -v
```

## Building Distributable

```bash
# Using PyInstaller
pip install pyinstaller
pyinstaller --onefile --windowed --icon=icon.ico changedet.py
```

## License

MIT License - see LICENSE file for details.

## Contributing

1. Fork the repository
2. Create feature branch
3. Make changes with tests
4. Submit Pull Request

## Acknowledgments

- OpenCV team for computer vision algorithms
- Andrew Sobral for BGSLibrary/SuBSENSE
- OC-SORT authors for tracking algorithm
- OpenCV community for background subtraction algorithms

## Support

For issues and feature requests, please use GitHub Issues.