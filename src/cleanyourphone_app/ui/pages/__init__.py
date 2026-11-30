"""Feature pages registered into the main window stack."""

from .ads_review import AdsReviewPage
from .apply import ApplyPage
from .backup import BackupPage
from .base import Page
from .blocked import SAFETY_DOCS_URL, BlockedPage
from .check import CheckPage
from .common_review import CommonReviewPage
from .connect import ConnectPage
from .done import DonePage
from .guides import GuidesPage
from .restart_check import RestartCheckPage
from .review import ReviewPage
from .setup import ANDROID_SDK_TERMS_URL, SetupPage
from .welcome import WelcomePage

__all__ = [
    "ANDROID_SDK_TERMS_URL",
    "SAFETY_DOCS_URL",
    "AdsReviewPage",
    "ApplyPage",
    "BackupPage",
    "BlockedPage",
    "CheckPage",
    "CommonReviewPage",
    "ConnectPage",
    "DonePage",
    "GuidesPage",
    "Page",
    "RestartCheckPage",
    "ReviewPage",
    "SetupPage",
    "WelcomePage",
]
