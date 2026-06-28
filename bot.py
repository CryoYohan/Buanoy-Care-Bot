import os
import telebot
import requests
from google import genai
from pydantic import BaseModel, Field
from typing import Literal
from datetime import datetime, timedelta
from dotenv import load_dotenv

# Load credentials securely
load_dotenv()
TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
GEMINI_KEY = os.getenv("GEMINI_API_KEY")
NOTION_TOKEN = os.getenv("NOTION_TOKEN")
NOTION_DB_ID = os.getenv("NOTION_DATABASE_ID")

# Initialize Telegram & the new Google GenAI Client
bot = telebot.TeleBot(TELEGRAM_TOKEN)
client = genai.Client(api_key=GEMINI_KEY)

# Notion API Configuration Headers
NOTION_HEADERS = {
    "Authorization": f"Bearer {NOTION_TOKEN}",
    "Content-Type": "application/json",
    "Notion-Version": "2022-06-28"
}


# The Pydantic Schema from Phase 3
class TriageData(BaseModel):
    category: Literal["Check-up", "Vaccination", "Emergency", "Maternal Care", "General Consultation", "Greeting", "Irrelevant"] = Field(
        description="The classification of the visit. Use 'Greeting' if they just say hello, or 'Irrelevant' for non-medical chat."
    )
    priority: Literal["High", "Medium", "Low", "None"] = Field(
        description="The urgency of the situation. Use 'None' for greetings."
    )
    duration_minutes: int = Field(
        description="Estimated time needed in minutes. Use 0 for greetings."
    )
    requires_doctor: bool = Field(
        description="True if the symptoms/request strictly require a doctor's diagnosis (e.g., severe illness, prescribing medicine). False for routine clinic tasks (e.g., basic vaccinations, weighing, simple clearances)."
    )

def triage_symptom(user_text):
    """Sends resident text to Gemini and gets beautifully structured Pydantic data."""
    prompt = f"""
    You are an expert medical triage assistant for the Buanoy health center in Balamban.
    A resident has sent the following message (likely in Cebuano or Bisaya): "{user_text}"
    Analyze the message and classify their medical needs.
    """
    try:
        response = client.models.generate_content(
            model='gemini-2.5-flash',
            contents=prompt,
            config={
                'response_mime_type': 'application/json',
                'response_schema': TriageData,
                'temperature': 0.1
            }
        )
        return response.parsed
    except Exception as e:
        print(f"Gemini API Error: {e}")
        return None


def get_next_available_time(duration_minutes):
    """Queries Notion for existing entries and calculates the next open appointment slot."""
    url = f"https://api.notion.com/v1/databases/{NOTION_DB_ID}/query"

    payload = {
        "sorts": [{"property": "Time", "direction": "descending"}]
    }

    try:
        res = requests.post(url, json=payload, headers=NOTION_HEADERS)
        data = res.json()
        results = data.get("results", [])

        if results:
            latest_appointment = results[0]
            latest_time_str = latest_appointment["properties"]["Time"]["date"]["start"]
            latest_time = datetime.fromisoformat(latest_time_str.split("+")[0])
            next_slot = latest_time + timedelta(minutes=duration_minutes + 15)

            if next_slot < datetime.now():
                next_slot = datetime.now() + timedelta(minutes=15)
        else:
            next_slot = datetime.now() + timedelta(minutes=15)

        # --- NEW: CLINIC HOURS ENFORCEMENT (8 AM to 4 PM) ---
        # If the slot falls before 8:00 AM, push it to 8:00 AM today
        if next_slot.hour < 8:
            next_slot = next_slot.replace(hour=8, minute=0, second=0, microsecond=0)

        # If the slot falls at 4:00 PM (16:00) or later, push it to 8:00 AM the next day
        elif next_slot.hour >= 16:
            next_slot = (next_slot + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)

        return next_slot.isoformat()

    except Exception as e:
        print(f"Error querying Notion calendar: {e}")
        return (datetime.now() + timedelta(minutes=15)).isoformat()


def book_appointment_in_notion(patient_name, symptoms, category, time_iso):
    """Inserts a structured patient record directly into your Notion Database."""
    url = "https://api.notion.com/v1/pages"

    payload = {
        "parent": {"database_id": NOTION_DB_ID},
        "properties": {
            "Patient Name": {
                "title": [
                    {"text": {"content": patient_name}}
                ]
            },
            "Symptoms": {
                "rich_text": [
                    {"text": {"content": symptoms}}
                ]
            },
            "Time": {
                "date": {"start": time_iso}
            },
            "Status": {
                "status": {"name": "Waiting"}
            }
        }
    }

    res = requests.post(url, json=payload, headers=NOTION_HEADERS)

    # DEBUGGING LIGHTHOUSE: If it fails, print the exact reason
    if res.status_code != 200:
        print("\n❌ --- NOTION API ERROR ---")
        print(f"Status Code: {res.status_code}")
        print(f"Response: {res.text}")
        print("---------------------------\n")

    return res.status_code == 200


def generate_cebuano_reply(patient_name, category, time_iso):
    """Uses Gemini to format a warm, conversational confirmation in Cebuano."""
    # Convert ISO time into a readable format (e.g., 02:30 PM, June 29)
    try:
        dt = datetime.fromisoformat(time_iso.split("+")[0])
        readable_time = dt.strftime("%I:%M %p, %B %d")
    except Exception:
        readable_time = time_iso

    prompt = f"""
    You are Buanoy CareBot, the friendly automated assistant for the Buanoy health center.
    A resident named {patient_name} just successfully booked a slot.
    Category: {category}
    Scheduled Time: {readable_time}

    Write a warm, empathetic, and respectful 2-to-3 sentence confirmation message in conversational Cebuano.
    Confirm their appointment time, tell them their slot is reserved, and gently remind them to arrive 5 minutes early. 
    Do not use formatting like bolding or asterisks. Keep it natural.
    """

    try:
        response = client.models.generate_content(
            model='gemini-2.5-flash',
            contents=prompt,
            config={'temperature': 0.7}  # Higher temperature for more natural language
        )
        return response.text
    except Exception as e:
        print(f"Gemini formatting error: {e}")
        return f"Salamat, {patient_name}. Naka-book na ang imong schedule para sa {category} karong {readable_time}. Palihug pag-abot 5 minutos sa dili pa ang imong oras."

@bot.message_handler(commands=['start', 'help'])
def send_welcome(message):
    welcome_text = (
        "Maayong adlaw! Ako ang Buanoy CareBot. \n"
        "Palihug isulat ang imong ngalan ug unsay imong gibati o unsay imong kinahanglan sa health center karong adlawa."
    )
    bot.reply_to(message, welcome_text)


@bot.message_handler(func=lambda message: True)
def handle_resident_flow(message):
    user_text = message.text
    sender_name = message.from_user.first_name

    print(f"\n[1] Incoming text: '{user_text}' from {sender_name}")

    # --- LAYER 1: Fast Python String Matching ---
    # This catches simple hellos instantly without wasting Gemini API quotas
    basic_greetings = ["hi", "hello", "maayong adlaw", "good morning", "good afternoon", "hey", "oy", "kumusta"]
    if user_text.lower().strip() in basic_greetings:
        bot.reply_to(message,
                     f"Maayong adlaw, {sender_name}! Ako ang Buanoy CareBot. Unsa may atong ikabasi o gipamati karon? Palihug isulat aron maka-schedule ta sa health center.")
        return

    # If it's not a basic greeting, proceed with triage
    bot.reply_to(message,
                 "Nadawat nako ang imong mensahe. Ginasusi nako ang schedule sa clinic, palihug hulat kadiyot...")

    # --- LAYER 2: AI Intent Catching ---
    print("[2] Processing modern triage...")
    triage = triage_symptom(user_text)

    if not triage:
        bot.reply_to(message, "Adunay gamay nga problema sa system. Palihug sulayi pag-usab.")
        return

    # Catch non-medical AI classifications before they trigger the Calendar/Notion check
    if triage.category in ["Greeting", "Irrelevant"]:
        bot.reply_to(message,
                     f"Palihug isulat ang imong kompleto nga gibati o gikinahanglan, {sender_name}, aron ma-schedule nato og tarong ang imong pagbisita.")
        return

    # 3. Extract types directly from the parsed object
    duration = triage.duration_minutes
    category = triage.category

    # 4. Compute optimal timeframe
    print(f"[3] Finding free slot for a {duration}-minute {category}...")
    next_slot_iso = get_next_available_time(duration)

    # 5. Save to Notion
    print("[4] Writing record to Notion database...")
    success = book_appointment_in_notion(sender_name, user_text, category, next_slot_iso)

    if success:
        print("[5] Generating Cebuano confirmation...")
        final_reply = generate_cebuano_reply(sender_name, category, next_slot_iso)
        bot.reply_to(message, final_reply)
        print("-> SUCCESS: Full cycle complete.")
    else:
        print("-> FAILURE: Check token or Database column names.")
        bot.reply_to(message,
                     "Pasayloa, adunay problema sa pag-save sa imong appointment. Palihug tawag sa health center.")

if __name__ == "__main__":
    print("Buanoy CareBot is running: Notion API & google-genai Integration Active.")
    bot.infinity_polling()