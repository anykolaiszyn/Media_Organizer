# Supported formats for images and videos
IMAGE_FORMATS = [
    '.jpg', '.jpeg', '.png', '.cr2', '.cr3', '.nef', '.arw', '.heic', '.heif', '.dng', '.webp',
    '.tif', '.tiff', '.bmp', '.gif', '.orf', '.rw2', '.raf', '.pef', '.srw', '.rwl',
    '.jp2', '.j2k', '.pbm', '.pgm', '.ppm', '.3fr', '.erf', '.mef', '.mos', '.iiq', '.kdc',
    '.jxr', '.wdp', '.hdp', '.srf', '.sr2', '.svg'
]
VIDEO_FORMATS = [
    '.mp4', '.mov', '.qt', '.avi', '.mkv', '.wmv', '.flv', '.webm', '.mts', '.m2ts', '.3gp', '.3g2',
    '.mpg', '.mpeg', '.m4v', '.ts', '.asf', '.vob', '.ogv', '.divx', '.rm', '.rmvb'
]
SUPPORTED_FORMATS = IMAGE_FORMATS + VIDEO_FORMATS

# CreationDate (iPhone, local time) comes before CreateDate, which phones store in UTC:
# an 8pm Jan 31 clip would otherwise be filed under February.
DEFAULT_DATE_TAGS = ['DateTimeOriginal', 'CreationDate', 'CreateDate', 'MediaCreateDate', 'TrackCreateDate']
