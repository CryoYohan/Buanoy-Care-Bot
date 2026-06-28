import os
import telebot
import requests
from google import genai
from pydantic import BaseModel, Field
from typing import Literal
from datetime import datetime, timedelta
from dotenv import load_dotenv

# Load credentials
load_dotenv()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
GEMINI_KEY = os.getenv("GEMINI_API_KEY")
NOTION_TOKEN = os.getenv("NOTION_TOKEN")
NOTION_DB_ID = os.getenv("NOTION_DATABASE_ID")
DOCTOR_DB_ID = os.getenv("DOCTOR_DB_ID")

# Initialize clients
bot = telebot.TeleBot(TELEGRAM_TOKEN)
client = genai.Client(api_key=GEMINI_KEY)

NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Content-Type": "application/json",
    "Notion-Version": "2022-06-28"
}


class TriageData(BaseModel):
    category: Literal[
        "Check-up", "Vaccination", "Emergency", "Maternal Care", "General Consultation", "Greeting", "Irrelevant"] = Field(
        description="The classification of the visit. Use 'Greeting' if they just say hello, or 'Irrelevant' for non-medical chat."
    )
    priority: Literal["High", "Medium", "Low", "None"] = Field(
        description="The urgency of the situation. Use 'None' for greetings."
    )
    duration_minutes: int = Field(
        description="Estimated time needed in minutes. Use 0 for greetings."
    )
    requires_doctor: bool = Field(
        description="True if the symptoms strictly require a doctor's diagnosis/prescription. False for routine tasks like basic vaccinations or weighing."
    )


def triage_symptom(user_text):
    """Sends resident text to Gemini and gets structured Pydantic data."""
    prompt = f"""
    You are an expert medical triage assistant for the Buanoy health center in Balamban.
    A resident has sent the following message (likely in Cebuano or Bisaya): "{user_text}"
    Analyze the message, classify their medical needs, and determine if they require a doctor.
    """
    try:
        response = client.models.generate_content(
            model='gemini-2.5-flash',
            contents=prompt,
            config={'response_mime_type': 'application/json', 'response_schema': TriageData, 'temperature': 0.1}
        )
        return response.parsed
    except Exception as e:
        print(f"Gemini API Error: {e}")
        return None


def get_upcoming_doctor_dates(start_date_str):
    """Queries the Doctor Schedule for upcoming dates where the Doctor is explicitly marked present."""
    url = f"https://api.notion.com/v1/databases/{DOCTOR_DB_ID}/query"

    payload = {
        "filter": {
            "and": [
                {
                    "property": "Date",
                    "date": {"on_or_after": start_date_str}
                },
                {
                    "property": "Doctor Present",
                    "checkbox": {"equals": True}
                }
            ]
        },
        "sorts": [{"property": "Date", "direction": "ascending"}]
    }

    try:
        res = requests.post(url, json=payload, headers=NOTION_HEADERS)

        # Print raw error if Notion rejects it so we can debug connection issues
        if res.status_code != 200:
            print(f"❌ Notion API Error: {res.text}")
            return []

        results = res.json().get("results", [])

        available_dates = []
        for row in results:
            # Extract just the YYYY-MM-DD from the Notion date object
            date_val = row["properties"]["Date"]["date"]["start"].split("T")[0]
            available_dates.append(date_val)

        return available_dates
    except Exception as e:
        print(f"Error checking doctor database: {e}")
        return []

def get_next_available_time(duration_minutes):
    """Queries Notion for existing entries and calculates the next open appointment slot clamped between 8 AM and 4 PM."""
    url = f"https://api.notion.com/v1/databases/{NOTION_DB_ID}/query"
    payload = {"sorts": [{"property": "Time", "direction": "descending"}]}

    try:
        res = requests.post(url, json=payload, headers=NOTION_HEADERS)
        results = res.json().get("results", [])

        if results:
            latest_time_str = results[0]["properties"]["Time"]["date"]["start"]
            latest_time = datetime.fromisoformat(latest_time_str.split("+")[0])
            next_slot = latest_time + timedelta(minutes=duration_minutes + 15)

            if next_slot < datetime.now():
                next_slot = datetime.now() + timedelta(minutes=15)
        else:
            next_slot = datetime.now() + timedelta(minutes=15)

        # --- TIME BOUNDARY CLAMPING (8:00 AM - 4:00 PM) ---
        if next_slot.hour < 8:
            next_slot = next_slot.replace(hour=8, minute=0, second=0, microsecond=0)
        elif next_slot.hour >= 16:
            next_slot = (next_slot + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)

        return next_slot
    except Exception as e:
        print(f"Error calculating calendar logic: {e}")
        return datetime.now() + timedelta(minutes=15)


def book_appointment_in_notion(patient_name, symptoms, category, time_iso):
    """Inserts a structured patient record directly into your main Notion Database."""
    url = "https://api.notion.com/v1/pages"
    payload = {
        "parent": {"database_id": NOTION_DB_ID},
        "properties": {
            "Patient Name": {"title": [{"text": {"content": patient_name}}]},
            "Symptoms": {"rich_text": [{"text": {"content": symptoms}}]},
            "Time": {"date": {"start": time_iso}},
            "Status": {"status": {"name": "Waiting"}}
        }
    }
    res = requests.post(url, json=payload, headers=NOTION_HEADERS)
    return res.status_code == 200


def generate_cebuano_reply(patient_name, category, time_iso):
    """Uses Gemini to format a natural conversational confirmation in Cebuano."""
    try:
        dt = datetime.fromisoformat(time_iso.split("+")[0])
        readable_time = dt.strftime("%I:%M %p, %B %d")
    except Exception:
        readable_time = time_iso

    prompt = f"Buanoy CareBot confirmation for {patient_name}. Category: {category}. Time: {readable_time}. natural 2-sentence Cebuano reply confirming slot, arrive 5 mins early, no asterisks."
    try:
        response = client.models.generate_content(model='gemini-2.5-flash', contents=prompt)
        return response.text
    except Exception:
        return f"Salamat {patient_name}. Naka-book na ka para sa {category} karong {readable_time}. Palihug pag-abot 5 minutos sa dili pa ang imong oras."


@bot.message_handler(commands=['start', 'help'])
def send_welcome(message):
    bot.reply_to(message,
                 "Maayong adlaw! Ako ang Buanoy CareBot. Palihug isulat ang imong ngalan ug unsay imong gipamati karong adlawa.")


@bot.message_handler(func=lambda message: True)
def handle_resident_flow(message):
    user_text = message.text
    sender_name = message.from_user.first_name

    # Layer 1: Fast Filter
    if user_text.lower().strip() in ["hi", "hello", "maayong adlaw", "kumusta", "good morning"]:
        bot.reply_to(message,
                     f"Maayong adlaw, {sender_name}! Ako ang Buanoy CareBot. Unsa may atong gipamati karon aron matabangan ka nako og schedule?")
        return

    bot.reply_to(message,
                 "Nadawat nako ang imong mensahe. Ginasusi nako ang schedule sa clinic, palihug hulat kadiyot...")

    # Layer 2: AI Triage Analysis
    triage = triage_symptom(user_text)
    if not triage or triage.category in ["Greeting", "Irrelevant"]:
        bot.reply_to(message,
                     f"Palihug isulat ang imong kompleto nga gibati o gikinahanglan, {sender_name}, aron ma-schedule nato og tarong ang imong pagbisita.")
        return

    # Calculate target time slot
    next_slot_datetime = get_next_available_time(triage.duration_minutes)
    target_date_str = next_slot_datetime.strftime("%Y-%m-%d")
    next_slot_iso = next_slot_datetime.isoformat()

    # Layer 3: Doctor Availability Gate
    if triage.requires_doctor:
        print("-> [ATTENTION] Request requires a doctor. Verifying availability...")

        # Get today's date in YYYY-MM-DD format
        today_str = datetime.now().strftime("%Y-%m-%d")
        upcoming_dates = get_upcoming_doctor_dates(today_str)

        if target_date_str not in upcoming_dates:
            if upcoming_dates:
                # Grab the next 1 or 2 available dates to suggest to the user
                next_dates_formatted = ", ".join(upcoming_dates[:2])
                bot.reply_to(message,
                             f"Pasayloa mi, {sender_name}. Ang imong gipamati kinahanglan makit-an sa Doctor, apan out ang Doctor karong adlawa. Ang sunod nga available nga schedule sa Doctor kay karong {next_dates_formatted}. Palihug pag-message og balik aning mga adlawa aron ma-schedule ka.")
            else:
                # Fallback if the database is completely empty or unchecked
                bot.reply_to(message,
                             f"Pasayloa mi, {sender_name}. Ang imong gipamati kinahanglan makit-an sa Doctor, apan wala pa'y nabutang nga schedule ang Doctor karon. Palihug kontaka ang health center para sa dugang impormasyon o emergency.")
            return

    # Layer 4: Commit Booking to Notion
    success = book_appointment_in_notion(sender_name, user_text, triage.category, next_slot_iso)
    if success:
        final_reply = generate_cebuano_reply(sender_name, triage.category, next_slot_iso)
        bot.reply_to(message, final_reply)
    else:
        bot.reply_to(message,
                     "Pasayloa, adunay gamay nga problema sa pag-save sa imong schedule. Palihug sulayi pag-usab.")


if __name__ == "__main__":
    print("Buanoy CareBot Production Script: Active and Protected.")
    bot.infinity_polling()