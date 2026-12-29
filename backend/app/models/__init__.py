from app.models.activity import Activity  # noqa: F401
from app.models.appeal import Appeal  # noqa: F401
from app.models.banned_email import BannedEmail  # noqa: F401
from app.models.block import Block  # noqa: F401
from app.models.collection import Collection, CollectionMovie  # noqa: F401
from app.models.community import (  # noqa: F401
    Community,
    CommunityMember,
    CommunityMedia,
    CommunityPost,
    CommunityReply,
    CommunityPostLike,
    CommunityReplyLike,
    CommunityInvitation,
)
from app.models.currently_watching import CurrentlyWatching  # noqa: F401
from app.models.device_token import DeviceToken  # noqa: F401
from app.models.episode import Episode  # noqa: F401
from app.models.episode_watched import EpisodeWatched  # noqa: F401
from app.models.favorite import Favorite  # noqa: F401
from app.models.feedback import Feedback  # noqa: F401
from app.models.finish_by_goal import FinishByGoal  # noqa: F401
from app.models.friendship import Friendship  # noqa: F401
from app.models.genre import Genre  # noqa: F401
from app.models.household import (  # noqa: F401
    Household,
    HouseholdInvite,
    HouseholdItem,
    HouseholdMember,
    HouseholdSession,
    HouseholdSessionVote,
)
from app.models.movie import Movie  # noqa: F401
from app.models.movie_video import MovieVideo  # noqa: F401
from app.models.notification import Notification  # noqa: F401
from app.models.processed_stripe_event import ProcessedStripeEvent  # noqa: F401
from app.models.provider import Provider  # noqa: F401
from app.models.recommendation import Recommendation  # noqa: F401
from app.models.report import Report  # noqa: F401
from app.models.review import Review  # noqa: F401
from app.models.review_like import ReviewLike  # noqa: F401
from app.models.rewatch import Rewatch  # noqa: F401
from app.models.season import Season  # noqa: F401
from app.models.season_rating import SeasonRating  # noqa: F401
from app.models.sent_episode_alert import SentEpisodeAlert  # noqa: F401
from app.models.sent_premiere_alert import SentPremiereAlert  # noqa: F401
from app.models.sent_resume_reminder import SentResumeReminder  # noqa: F401
from app.models.shelf import Shelf  # noqa: F401
from app.models.shelf_item import ShelfItem  # noqa: F401
from app.models.show import Show  # noqa: F401
from app.models.show_video import ShowVideo  # noqa: F401
from app.models.subscription import Subscription  # noqa: F401
from app.models.title_doc import TitleDoc  # noqa: F401
from app.models.title_recs import RecCandidate, TitleRecs  # noqa: F401
from app.models.job_daily import JobDaily  # noqa: F401
from app.models.title_sync import SyncCursor, TitleEvent, TitleSync  # noqa: F401
from app.models.user import User  # noqa: F401
from app.models.user_collection_ranking import UserCollectionRanking  # noqa: F401
from app.models.user_streaming_service import UserStreamingService  # noqa: F401
from app.models.user_visit import UserVisit  # noqa: F401
from app.models.watched import Watched  # noqa: F401
from app.models.watchlist import Watchlist  # noqa: F401
