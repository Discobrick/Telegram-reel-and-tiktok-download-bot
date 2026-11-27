"""
Telegram bot for downloading videos from various platforms.

This module provides a Telegram bot that can download videos from platforms
like 9GAG, Twitter/X, Instagram Reels, TikTok, Facebook Reels, and YouTube Shorts.
"""
import json
import sqlite3
import logging as log
from logging.handlers import RotatingFileHandler
import os
import re
import traceback
import asyncio
import concurrent.futures
import requests
from telegram import Update
from telegram import BotCommand
from telegram import ReactionTypeEmoji
from telegram.ext import ApplicationBuilder, MessageHandler, filters, CommandHandler, MessageReactionHandler

from scraper import download_reel

# File path for persistent preferences - using /data for the named Docker volume
PREFERENCES_FILE = os.environ.get('PREFERENCES_FILE', '/data/preferences.json')
DATA_DIR = os.path.dirname(PREFERENCES_FILE)
SOURCE_REACTION = "🤔"

# Create a fallback directory for logs if DATA_DIR isn't writable
try:
    os.makedirs(DATA_DIR, exist_ok=True)
    # Test if the directory is writable by creating a temporary file
    test_file = os.path.join(DATA_DIR, '.write_test')
    with open(test_file, 'w') as f:
        f.write('test')
    os.remove(test_file)
    # DATA_DIR is writable, use it
    LOG_DIR = DATA_DIR
except (IOError, PermissionError):
    # DATA_DIR not writable, use a local directory instead
    LOG_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs')
    os.makedirs(LOG_DIR, exist_ok=True)
    print(f"Warning: Cannot write to {DATA_DIR}, using {LOG_DIR} instead")

# Log files paths
ERROR_LOG_FILE = os.environ.get('ERROR_LOG_FILE', os.path.join(LOG_DIR, 'error.log'))
FAILED_LINKS_LOG_FILE = os.environ.get('FAILED_LINKS_LOG_FILE', os.path.join(LOG_DIR, 'failed_links.log'))
DB_FILE = os.environ.get('DB_FILE', os.path.join(LOG_DIR, 'bot.db'))

# Configure logging to file and console
log.basicConfig(
    level=log.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        # Rotate: nothing ever truncates this file, and it lives on the data volume
        RotatingFileHandler(ERROR_LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=3),
        log.StreamHandler()
    ]
)

logger = log.getLogger(__name__)

# Store preferences by chat_id and user_id
# Format: preferences[chat_id][user_id] = {'show_description': bool, 'target_chat_id': int, ...}
preferences = {}

# Thread pool executor for parallel downloads
# We'll limit the number of concurrent downloads to avoid overwhelming the system
MAX_WORKERS = os.environ.get('MAX_WORKERS', 5)
thread_pool = concurrent.futures.ThreadPoolExecutor(max_workers=int(MAX_WORKERS))

# All access happens on the event loop thread, so one module-level connection is fine.
db = sqlite3.connect(DB_FILE)
# One row per (chat, user); user_id 0 holds chat-wide settings. data is the prefs dict as JSON.
# ponytail: JSON blob per row keeps the in-memory dict and every handler unchanged;
# split into columns only if you ever need to query by a single setting
db.execute("""CREATE TABLE IF NOT EXISTS preferences (
    chat_id INTEGER, user_id INTEGER, data TEXT NOT NULL,
    PRIMARY KEY (chat_id, user_id))""")
# Sent videos awaiting a possible source reveal.
# Caption is stored because reaction updates don't include the message content.
# ponytail: rows are never pruned (~200 bytes/video); DELETE WHERE created_at < ... if it ever matters
db.execute("""CREATE TABLE IF NOT EXISTS sources (
    chat_id INTEGER, message_id INTEGER, url TEXT, caption TEXT,
    created_at INTEGER DEFAULT (strftime('%s', 'now')),
    PRIMARY KEY (chat_id, message_id))""")
db.commit()

# Telegram's bot API refuses uploads larger than 50 MB
MAX_UPLOAD_BYTES = 50 * 1024 * 1024

def _write_preferences():
    """Replace all stored preferences in one transaction: all or nothing."""
    with db:
        db.execute("DELETE FROM preferences")
        db.executemany("INSERT INTO preferences (chat_id, user_id, data) VALUES (?, ?, ?)",
                       [(chat_id, user_id, json.dumps(prefs))
                        for chat_id, chat_prefs in preferences.items()
                        for user_id, prefs in chat_prefs.items()])

def migrate_json_preferences():
    """One-time import of the legacy preferences.json; the file is kept as .migrated afterwards."""
    global preferences
    if not os.path.exists(PREFERENCES_FILE):
        return
    try:
        with open(PREFERENCES_FILE, 'r', encoding='utf-8') as f:
            string_prefs = json.load(f)
        # JSON keys are strings; convert back to ints
        preferences = {int(chat_id): {int(user_id): prefs for user_id, prefs in chat_prefs.items()}
                       for chat_id, chat_prefs in string_prefs.items()}
        _write_preferences()
    except (OSError, ValueError, AttributeError, sqlite3.Error) as e:
        # Leave the JSON file in place so the next start retries
        logger.error("Failed to migrate %s, starting with empty preferences: %s", PREFERENCES_FILE, str(e))
        preferences = {}
        return
    try:
        os.replace(PREFERENCES_FILE, PREFERENCES_FILE + '.migrated')
    except OSError as e:
        logger.warning("Migrated preferences but could not rename %s: %s", PREFERENCES_FILE, str(e))
    logger.info("Migrated %d chats from %s to %s", len(preferences), PREFERENCES_FILE, DB_FILE)

def load_preferences():
    """Load preferences from SQLite, importing the legacy JSON file on first run."""
    global preferences
    preferences = {}
    for chat_id, user_id, data in db.execute("SELECT chat_id, user_id, data FROM preferences"):
        preferences.setdefault(chat_id, {})[user_id] = json.loads(data)
    if not preferences:
        migrate_json_preferences()
    logger.info("Preferences loaded from %s", DB_FILE)

def save_preferences():
    """Save preferences to SQLite."""
    try:
        _write_preferences()
        logger.info("Preferences saved to %s", DB_FILE)
    except sqlite3.Error as e:
        logger.error("Failed to save preferences: %s", str(e))

def save_source(chat_id, message_id, url, caption):
    try:
        db.execute("INSERT OR REPLACE INTO sources (chat_id, message_id, url, caption) VALUES (?, ?, ?, ?)",
                   (chat_id, message_id, url, caption))
        db.commit()
    except sqlite3.Error as e:
        logger.error("Failed to save source for %s:%s: %s", chat_id, message_id, str(e))

async def reveal_source(update: Update, context) -> None:
    """Append the source link to a bot video when someone reacts with 🤔. One-way: the row is consumed."""
    reaction = update.message_reaction
    if not any(getattr(r, 'emoji', None) == SOURCE_REACTION for r in reaction.new_reaction):
        return
    chat_id, message_id = reaction.chat.id, reaction.message_id
    if not preferences.get(chat_id, {}).get(0, {}).get('source_reveal', True):
        return
    row = db.execute("SELECT url, caption FROM sources WHERE chat_id = ? AND message_id = ?",
                     (chat_id, message_id)).fetchone()
    if row is None:
        return  # not our video, or link already added
    url, caption = row
    new_caption = f"{caption}\n\n🔗 {url}"
    try:
        if len(new_caption) <= 1024:
            await context.bot.edit_message_caption(chat_id=chat_id, message_id=message_id, caption=new_caption)
        else:  # caption already full (long description): reply with the link instead
            await context.bot.send_message(chat_id=chat_id, text=f"🔗 {url}",
                                           reply_to_message_id=message_id, disable_notification=True)
    except Exception as e:
        logger.error("Failed to reveal source for %s:%s: %s", chat_id, message_id, str(e))
        return  # row kept so a later reaction can retry
    db.execute("DELETE FROM sources WHERE chat_id = ? AND message_id = ?", (chat_id, message_id))
    db.commit()

def get_user_prefs(chat_id, user_id):
    """Get user preferences for a specific chat."""
    if chat_id not in preferences:
        preferences[chat_id] = {}

    if user_id not in preferences[chat_id]:
        preferences[chat_id][user_id] = {}

    return preferences[chat_id][user_id]

async def toggle_description(update: Update, _context) -> None:
    """Toggle showing descriptions for videos."""
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    user_prefs = get_user_prefs(chat_id, user_id)

    # Toggle the preference
    current_preference = user_prefs.get('show_description', False)
    user_prefs['show_description'] = not current_preference

    # Save preferences to persistent storage
    save_preferences()

    # Confirm to the user
    status = "enabled" if user_prefs['show_description'] else "disabled"
    await update.message.reply_text(f"Video descriptions are now {status} for your downloads in this chat.")
    logger.info("User %s in chat %s set description preference to %s", user_id, chat_id, status)

async def toggle_link(update: Update, _context) -> None:
    """Toggle including the original link with videos."""
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    user_prefs = get_user_prefs(chat_id, user_id)

    # Toggle the preference
    user_prefs['show_link'] = not user_prefs.get('show_link', False)

    # Save preferences to persistent storage
    save_preferences()

    # Confirm to the user
    status = "enabled" if user_prefs['show_link'] else "disabled"
    await update.message.reply_text(f"Original links are now {status} for your downloads in this chat.")
    logger.info("User %s in chat %s set link preference to %s", user_id, chat_id, status)

async def toggle_errors(update: Update, _context) -> None:
    """Toggle showing errors if missing permissions to delete original message."""
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    # Error preferences are not per-user
    user_prefs = get_user_prefs(chat_id, 0)

    # Toggle the preference
    current_preference = user_prefs.get('show_errors', True)
    user_prefs['show_errors'] = not current_preference

    # Save preferences to persistent storage
    save_preferences()

    # Confirm to the user
    status = "enabled" if user_prefs['show_errors'] else "disabled"
    await update.message.reply_text(f"Error display in this chat is now {status}")
    logger.info("User %s in chat %s set error preference to %s", user_id, chat_id, status)

async def toggle_silent(update: Update, _context) -> None:
    """Toggle silent failure mode — suppresses all error reactions and messages."""
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    chat_prefs = get_user_prefs(chat_id, 0)
    current = chat_prefs.get('silent_failures', False)
    chat_prefs['silent_failures'] = not current
    save_preferences()
    status = "enabled" if chat_prefs['silent_failures'] else "disabled"
    await update.message.reply_text(f"Silent failure mode is now {status} for this chat.")
    logger.info("User %s in chat %s set silent_failures to %s", user_id, chat_id, status)

async def toggle_source(update: Update, _context) -> None:
    """Toggle revealing the source link when someone reacts 🤔 to a video."""
    chat_id = update.effective_chat.id
    user_id = update.effective_user.id
    chat_prefs = get_user_prefs(chat_id, 0)
    chat_prefs['source_reveal'] = not chat_prefs.get('source_reveal', True)
    save_preferences()
    status = "enabled" if chat_prefs['source_reveal'] else "disabled"
    await update.message.reply_text(f"Source link on {SOURCE_REACTION} reaction is now {status} for this chat.")
    logger.info("User %s in chat %s set source_reveal to %s", user_id, chat_id, status)

async def set_topic_channel(update: Update, _context) -> None:
    """Set current topic/channel as target for video downloads."""
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id
    message_thread_id = update.effective_message.message_thread_id if hasattr(update.effective_message, 'message_thread_id') else None

    user_prefs = get_user_prefs(chat_id, user_id)

    # Save the target channel/topic information
    user_prefs['target_chat_id'] = chat_id
    user_prefs['target_topic_id'] = message_thread_id

    # Save preferences to persistent storage
    save_preferences()

    # Create confirmation message based on whether it's a topic or just a chat
    if message_thread_id:
        await update.message.reply_text("✅ This topic has been set as your target for video downloads.")
        logger.info("User %s in chat %s set topic %s as target", user_id, chat_id, message_thread_id)
    else:
        await update.message.reply_text("✅ This chat has been set as your target for video downloads.")
        logger.info("User %s in chat %s set chat %s as target", user_id, chat_id, chat_id)

async def clear_topic_channel(update: Update, _context) -> None:
    """Clear the target topic/channel setting."""
    user_id = update.effective_user.id
    chat_id = update.effective_chat.id

    user_prefs = get_user_prefs(chat_id, user_id)

    if 'target_chat_id' in user_prefs:
        del user_prefs['target_chat_id']
    if 'target_topic_id' in user_prefs:
        del user_prefs['target_topic_id']

    # Save preferences to persistent storage
    save_preferences()

    await update.message.reply_text("❌ Target topic/chat has been cleared. Videos will now be sent to the chat where links are shared.")
    logger.info("User %s in chat %s cleared target chat/topic setting", user_id, chat_id)

def is_facebook_marketplace_url(url):
    """Check if a Facebook share URL resolves to a Marketplace listing."""
    if "facebook.com/share" not in url and "fb.watch" not in url:
        return False
    try:
        response = requests.head(url, allow_redirects=True, timeout=5)
        return "/marketplace/" in response.url
    except requests.RequestException as e:
        logger.warning("Could not resolve %s to check for Marketplace: %s", url, str(e))
        return False

def process_single_url(url, update, context, show_description, show_link, target_chat_id, target_topic_id):
    """Process a single URL for download and sending to the user.

    This function runs in a separate thread for each URL and returns the result.
    """
    try:
        logger.info("Processing URL: %s", url)

        if is_facebook_marketplace_url(url):
            logger.info("Skipping Facebook Marketplace URL: %s", url)
            return None, None, url, None, None, None

        if show_description:
            # With descriptions enabled, include video info
            file_path, video_info = download_reel(url, get_description=True)
            full_caption = format_video_caption(update, video_info, url if show_link else None)
        else:
            # Without descriptions, just download the video
            file_path = download_reel(url)
            full_caption = from_user(update)
            if show_link:
                full_caption += f"\n🔗 {url}"

        size = os.path.getsize(file_path)
        if size > MAX_UPLOAD_BYTES:
            os.remove(file_path)
            raise ValueError(
                f"Video is {size // (1024 * 1024)} MB, over Telegram's 50 MB upload limit"
            )

        # Check if caption exceeds Telegram's limit
        if len(full_caption) > 1024:
            # For the video, use a truncated caption
            caption = full_caption[:1021] + "..."

            # Prepare additional messages for the rest of the caption
            remaining_text = full_caption[1021:]

            # Split remaining text into chunks of 1024 characters (Telegram message limit)
            text_chunks = []
            while remaining_text:
                if len(remaining_text) <= 1024:
                    text_chunks.append(remaining_text)
                    remaining_text = ""
                else:
                    text_chunks.append(remaining_text[:1021] + "...")
                    remaining_text = remaining_text[1021:]
        else:
            caption = full_caption
            text_chunks = []

        return True, None, url, file_path, caption, text_chunks
    except Exception as e:
        error_msg = str(e)
        logger.error("Error processing URL %s: %s", url, error_msg)
        
        # Log the failed URL
        os.makedirs(os.path.dirname(FAILED_LINKS_LOG_FILE), exist_ok=True)
        with open(FAILED_LINKS_LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(f"{url} - Error: {str(e)}\n")
            
        return False, error_msg, url, None, None, None

async def download_url_in_thread(url, update, context, show_description, show_link, target_chat_id, target_topic_id):
    """Run the URL download process in a separate thread.
    
    This function wraps process_single_url to be run in a thread pool executor,
    enabling parallel downloads.
    """
    try:
        user_id = update.effective_user.id
        chat_id = update.effective_chat.id
        logger.info("Starting new download thread for URL: %s (User: %s, Chat: %s)", url, user_id, chat_id)
        
        # Use run_in_executor to run the CPU-bound download operation in a separate thread
        return await asyncio.get_event_loop().run_in_executor(
            thread_pool,
            lambda: process_single_url(url, update, context, show_description, show_link, target_chat_id, target_topic_id)
        )
    except Exception as e:
        logger.error("Error in download thread for URL %s: %s", url, str(e))
        # Must match the 6-tuple shape the caller unpacks
        return False, str(e), url, None, None, None

async def download(update: Update, context) -> None:
    """Gets video URLs from a telegram message, downloads the videos, and sends messages with them."""
    try:
        await update.message.set_reaction(reaction=ReactionTypeEmoji("👀"))

        # Forwarded media carries its text in .caption, not .text
        message_text = update.message.text or update.message.caption or ""
        # dict.fromkeys de-duplicates while keeping the original order
        urls = list(dict.fromkeys(re.findall(r"(https?://\S+)", message_text)))
        if not urls:
            return

        user_id = update.effective_user.id
        chat_id = update.effective_chat.id
        
        # Get chat preferences
        chat_prefs = get_user_prefs(chat_id, 0)
        # Get user preferences for this specific chat
        user_prefs = get_user_prefs(chat_id, user_id)
        
        # Check if the user wants descriptions in this chat
        show_description = user_prefs.get('show_description', False)
        # Check if the user wants the original link included in this chat
        show_link = user_prefs.get('show_link', False)
        # Allow chat-level overrides for showing deletion errors
        show_errors = chat_prefs.get('show_errors', True)
        silent_failures = chat_prefs.get('silent_failures', False)
        
        # Check if the user has a designated target chat/topic for this chat
        target_chat_id = user_prefs.get('target_chat_id', None)
        target_topic_id = user_prefs.get('target_topic_id', None)
        
        # Use original chat if no target is set
        if target_chat_id is None:
            target_chat_id = update.effective_chat.id
            target_topic_id = update.effective_message.message_thread_id if hasattr(update.effective_message, 'message_thread_id') else None
        
        success_count = 0
        failure_count = 0
        skipped_count = 0

        # Use asyncio.gather with run_in_executor to run downloads in parallel
        tasks = []
        for url in urls:
            # Create a task for each URL to download and process
            task = asyncio.create_task(
                download_url_in_thread(url, update, context, show_description, show_link, target_chat_id, target_topic_id)
            )
            tasks.append(task)
        
        # Wait for all tasks to complete
        results = await asyncio.gather(*tasks)
        
        # Process results
        for success, error_msg, url, file_path, caption, text_chunks in results:
            if success is None:
                skipped_count += 1
                continue  # silently skip (e.g. Facebook Marketplace links)
            elif success:
                # Send the video with the caption
                try:
                    with open(file_path, 'rb') as video_file:
                        sent_message = await context.bot.send_video(
                            chat_id=target_chat_id,
                            message_thread_id=target_topic_id,
                            video=video_file,
                            caption=caption,
                            disable_notification=True,
                            read_timeout=600,
                            write_timeout=600,
                            connect_timeout=600,
                            pool_timeout=600,
                        )

                    # /togglelink already put the link in the caption; 🤔 would only duplicate it
                    if not show_link:
                        save_source(target_chat_id, sent_message.message_id, url, caption)

                    # Send additional messages with the rest of the caption if needed
                    for chunk in text_chunks:
                        await context.bot.send_message(
                            chat_id=target_chat_id,
                            message_thread_id=target_topic_id,
                            text=chunk,
                            disable_notification=True,
                            reply_to_message_id=sent_message.message_id
                        )

                    success_count += 1
                except Exception as e:
                    failure_count += 1
                    logger.error("Error sending video for URL %s: %s", url, str(e))
                    if not silent_failures:
                        await update.message.reply_text(f"❌ Failed to send video: {url}\nError: {str(e)[:100]}...")
                finally:
                    # Always clean up, otherwise failed sends pile up in temp/
                    try:
                        os.remove(file_path)
                    except OSError as e:
                        logger.warning("Could not remove temp file %s: %s", file_path, str(e))

            else:
                failure_count += 1
                if silent_failures:
                    logger.error("Silent failure for URL %s: %s", url, error_msg[:100])
                else:
                    # More specific error message - send to the original chat not the target
                    if "unsupported URL" in error_msg.lower():
                        logger.error(f"❌ Unsupported URL format: {url}")
                    elif "copyright" in error_msg.lower():
                        logger.error(f"❌ Content unavailable due to copyright: {url}")
                    else:
                        logger.error(f"❌ Failed to process URL: {url}\nError: {error_msg[:100]}...")
                    logger.error(traceback.format_exc())

        # One reaction for the whole message, so mixed results don't fight over it
        if not silent_failures:
            if failure_count:
                await update.message.set_reaction(reaction=ReactionTypeEmoji("🖕"))
            elif success_count:
                await update.message.set_reaction(reaction=ReactionTypeEmoji("⚡"))

        # Only delete the original once, and only if nothing failed — otherwise
        # we'd destroy the links the user still needs to retry
        if success_count and not failure_count and not skipped_count:
            try:
                await update.effective_message.delete()
            except Exception as e:
                logger.error("Error deleting original message: %s", str(e))
                if show_errors and not silent_failures:
                    await update.message.reply_text(f"❌ Error deleting original message.\nError: {str(e)[:100]}...")

    except Exception as e:
        await update.message.set_reaction(reaction=ReactionTypeEmoji("👎"))
        logger.error("General error: %s", str(e))
        logger.error(traceback.format_exc())
        
        # Ensure directory for failed links log exists
        os.makedirs(os.path.dirname(FAILED_LINKS_LOG_FILE), exist_ok=True)
        with open(FAILED_LINKS_LOG_FILE, 'a', encoding='utf-8') as f:
            f.write(f"{update.message.text or update.message.caption} - General error: {str(e)}\n")

def format_video_caption(update, video_info, url=None):
    """Format video information into a caption."""
    # Start with the user info
    caption = from_user(update) + "\n"

    # The link goes near the top so a long description can't push it past the
    # 1024 char caption limit and into a follow-up message
    if url:
        caption += f"🔗 {url}\n"

    caption += "\n"

    # Add video information. No markdown markers: descriptions are scraped and
    # would need escaping, and the send calls don't set parse_mode anyway
    caption += f"📹 {video_info.get('title', 'No title')}\n"

    # Add uploader if available
    if video_info.get('uploader') and video_info.get('uploader') != 'Unknown uploader':
        caption += f"👤 {video_info.get('uploader')}\n"
    
    # Format the date if available
    upload_date = video_info.get('upload_date')
    if upload_date and upload_date != 'Unknown date':
        try:
            formatted_date = f"{upload_date[6:8]}/{upload_date[4:6]}/{upload_date[0:4]}"
            caption += f"📅 {formatted_date}\n"
        except IndexError:
            pass
    
    # Add view count if available
    if video_info.get('view_count') and video_info.get('view_count') != 'Unknown views':
        caption += f"👁 {video_info.get('view_count')} views\n"
    
    # Add description without truncating
    description = video_info.get('description', '')
    if description and description != 'No description available':
        caption += f"{description}"
    
    return caption

def from_user(update):
    """Returns a formatted string with the username or first name of the user."""
    user = update.effective_user
    if user.username:
        return f"From @{user.username}"
    elif user.first_name:
        return f"From {user.first_name}"
    else:
        return "From an unknown user"


async def start(update: Update, _context) -> None:
    """Send a welcome message when the command /start is issued."""
    welcome_message = (
        "👋 Hello! I can download videos from various platforms.\n\n"
        "Just send me a message containing a link to a video from: "
        "9GAG, Twitter/X, Instagram Reels, TikTok, Facebook Reels, or YouTube Shorts."
    )
    await update.message.reply_text(welcome_message)

async def help_command(update: Update, _context) -> None:
    """Send a help message when the command /help is issued."""
    help_text = (
        "📋 *Commands*:\n"
        "/start - Start the bot\n"
        "/help - Show this help message\n"
        "/report - Generate a report of failed downloads\n"
        "/toggledesc - Toggle video descriptions on/off\n"
        "/togglelink - Toggle including the original link on/off\n"
        "/togglesilent - Toggle silent failure mode (no error reactions/messages)\n"
        "/togglesource - Toggle adding the source link when someone reacts 🤔 to a video\n"
        "/toggleerrors - Toggle message-deletion error reports on/off\n"
        "/settopic - Set current chat/topic as target for downloads\n"
        "/cleartopic - Clear target chat/topic setting\n\n"
        "📱 *Supported Platforms*:\n"
        "• 9GAG\n"
        "• Twitter/X\n"
        "• Instagram Reels\n"
        "• TikTok\n"
        "• Facebook Reels\n"
        "• YouTube Shorts"
    )
    await update.message.reply_text(help_text, parse_mode="Markdown")

async def test_func(update: Update, _context) -> None:
    """Sets a banana reaction to the message."""
    await update.message.set_reaction(reaction=ReactionTypeEmoji("🍌"))

async def create_failed_link_report(update: Update, _context) -> None:
    """Sends the content of failed_links.log to the user and clears the file."""
    try:
        # Check if failed links file exists
        if not os.path.exists(FAILED_LINKS_LOG_FILE):
            await update.message.reply_text("No failed links recorded.")
            return
            
        with open(FAILED_LINKS_LOG_FILE, 'r', encoding='utf-8') as f:
            failed_links = f.read()

        if not failed_links:
            await update.message.reply_text("No failed links recorded.")
            return

        # If the report is too long, split it or send as a file
        if len(failed_links) > 4000:
            # Create the temporary report file in the same persistent directory
            temp_report_file = os.path.join(DATA_DIR, 'report.txt')
            
            with open(temp_report_file, 'w', encoding='utf-8') as f:
                f.write(failed_links)

            with open(temp_report_file, 'rb') as f:
                await update.message.reply_document(
                    document=f,
                    filename='failed_links_report.txt',
                    caption="Report of failed downloads"
                )
            
            # Clean up temporary file
            try:
                os.remove(temp_report_file)
            except Exception as e:
                logger.warning("Could not remove temporary report file: %s", str(e))
        else:
            await update.message.reply_text(failed_links)

        # Clear the file after reporting
        try:
            with open(FAILED_LINKS_LOG_FILE, 'w', encoding='utf-8') as f:
                pass
            logger.info("Failed links report generated and file cleared")
        except Exception as e:
            logger.error("Could not clear failed links file: %s", str(e))
            await update.message.reply_text("Note: Could not clear failed links log.")
            
    except FileNotFoundError:
        await update.message.reply_text("No failed links recorded.")
    except Exception as e:
        logger.error("Error generating report: %s", str(e))
        await update.message.reply_text(f"Error generating report: {str(e)}")

async def register_commands(app) -> None:
    """Publish the command list so Telegram offers autocomplete."""
    await app.bot.set_my_commands([
        BotCommand("start", "Start the bot"),
        BotCommand("help", "Show the help message"),
        BotCommand("report", "Generate a report of failed downloads"),
        BotCommand("toggledesc", "Toggle video descriptions on/off"),
        BotCommand("togglelink", "Toggle including the original link on/off"),
        BotCommand("togglesilent", "Toggle silent failure mode"),
        BotCommand("togglesource", "Toggle source link on 🤔 reaction"),
        BotCommand("toggleerrors", "Toggle message-deletion error reports"),
        BotCommand("settopic", "Set this chat/topic as download target"),
        BotCommand("cleartopic", "Clear the target chat/topic"),
    ])

def main():
    """Start the bot."""
    # Load preferences from persistent storage
    load_preferences()

    # Create the Application and pass the bot's token
    app = ApplicationBuilder().token(os.environ.get("BOT_API_KEY")).post_init(register_commands).build()

    # Define regex patterns for each platform
    url_patterns = {
        "9gag": r".*9gag\.com\/gag\/.*",
        "twitter": r".*x\.com\/.*\/status\/.*",
        "instagram": r".*www.instagram\.com\/.*reel.*",
        "tiktok": r".*.tiktok.com\/.*",
        "facebook": (r"(.*www\.facebook\.com\/reel.*)|"
                    r"(.*fb\.watch\/.*)|"
                    r"(.*www\.facebook\.com\/share.*)"),
        "youtube": r".*(www\.|)youtube\.com\/shorts\/.*"
    }

    # Combined pattern
    combined_pattern = "|".join(f"({pattern})" for pattern in url_patterns.values())

    # Add handlers
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_command))
    app.add_handler(CommandHandler("report", create_failed_link_report))

    # Add handlers for preferences (as commands now)
    app.add_handler(CommandHandler("toggledesc", toggle_description))
    app.add_handler(CommandHandler("togglelink", toggle_link))
    app.add_handler(CommandHandler("toggleerrors", toggle_errors))
    # Kept for anyone with the old name in muscle memory
    app.add_handler(CommandHandler("toggle_errors", toggle_errors))
    app.add_handler(CommandHandler("togglesilent", toggle_silent))
    app.add_handler(CommandHandler("togglesource", toggle_source))
    app.add_handler(CommandHandler("settopic", set_topic_channel))
    app.add_handler(CommandHandler("cleartopic", clear_topic_channel))

    # Keep old message handlers for backward compatibility
    app.add_handler(MessageHandler(filters.Regex(r"^optInDescription$"), toggle_description))
    app.add_handler(MessageHandler(
        filters.Regex(r"^initCurrentTopicAsMemeBotTopic$"),
        set_topic_channel
    ))
    app.add_handler(MessageHandler(filters.Regex(r"^clearMemeBotTopic$"), clear_topic_channel))

    app.add_handler(MessageHandler(filters.Regex(combined_pattern), download))
    app.add_handler(MessageHandler(filters.Regex(r".*banana*."), test_func))
    # Only per-user reaction updates; anonymous count updates carry no message_reaction
    app.add_handler(MessageReactionHandler(
        reveal_source, message_reaction_types=MessageReactionHandler.MESSAGE_REACTION_UPDATED))

    # Start the Bot
    logger.info("Bot started")
    # Reaction updates are only delivered when explicitly requested
    app.run_polling(allowed_updates=Update.ALL_TYPES)

if __name__ == '__main__':
    main()
