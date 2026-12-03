import os
import time
import tempfile
from google import genai
import boto3
from supabase import create_client, Client
from PIL import Image, ImageDraw, ImageFont
import subprocess

# 1. Load Environment Variables
SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
CF_ACCOUNT_ID = os.environ.get("CF_ACCOUNT_ID")
CF_ACCESS_KEY_ID = os.environ.get("CF_ACCESS_KEY_ID")
CF_SECRET_ACCESS_KEY = os.environ.get("CF_SECRET_ACCESS_KEY")
CF_BUCKET_NAME = os.environ.get("CF_BUCKET_NAME")
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY")

# Initialize Supabase Client
supabase: Client = create_client(SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)

# Initialize Gemini Client
ai_client = genai.Client(api_key=GEMINI_API_KEY)

# Initialize Cloudflare R2 S3 Client
s3 = boto3.client(
    's3',
    endpoint_url=f"https://{CF_ACCOUNT_ID}.r2.cloudflarestorage.com",
    aws_access_key_id=CF_ACCESS_KEY_ID,
    aws_secret_access_key=CF_SECRET_ACCESS_KEY,
    region_name='auto'
)

def fetch_pending_job():
    response = supabase.table("video_jobs").select("*").eq("status", "pending").limit(1).execute()
    if response.data and len(response.data) > 0:
        return response.data[0]
    return None

def update_job_status(job_id, status, video_url=None, error_msg=None):
    update_data = {"status": status}
    if video_url:
        update_data["video_url"] = video_url
    if error_msg:
        update_data["error"] = error_msg
    supabase.table("video_jobs").update(update_data).eq("id", job_id).execute()

def generate_video_content(prompt):
    # Use Gemini to generate creative text/scenes for the video
    response = ai_client.models.generate_content(
        model="gemini-2.5-flash",
        contents=f"Create a short 3-line engaging text script for an AI video based on this prompt: {prompt}. Return only the lines separated by newlines."
    )
    return response.text.strip().split("\n")

def render_mp4_frames(lines, output_path):
    with tempfile.TemporaryDirectory() as tmpdir:
        frame_files = []
        # Generate frames using Pillow
        for i, line in enumerate(lines):
            img = Image.new('RGB', (720, 1280), color=(15, 23, 42)) # Dark slate background
            d = ImageDraw.Draw(img)

            # Draw simple text wrapping or lines
            d.text((50, 600), line.strip(), fill=(255, 255, 255))

            # Save multiple copies of the frame to give duration
            for f_idx in range(30): # 1 second per line at 30fps
                frame_name = os.path.join(tmpdir, f"frame_{i}_{f_idx:03d}.png")
                img.save(frame_name)
                frame_files.append(frame_name)

        # Use ffmpeg to compile frames into an MP4 video
        list_file_path = os.path.join(tmpdir, "frames.txt")
        with open(list_file_path, "w") as f:
            for frame in frame_files:
                f.write(f"file '{frame}'\nduration 0.033\n")

        cmd = [
            "ffmpeg", "-y", "-f", "concat", "-safe", "0",
            "-i", list_file_path, "-c:v", "libx264",
            "-pix_fmt", "yuv420p", output_path
        ]
        subprocess.run(cmd, check=True)

def main():
    print("Checking for pending video jobs...")
    job = fetch_pending_job()
    if not job:
        print("No pending jobs found. Exiting.")
        return

    job_id = job["id"]
    prompt = job["prompt"]
    print(f"Processing Job ID {job_id} with prompt: '{prompt}'")

    try:
        update_job_status(job_id, "processing")

        # 1. Generate script via Gemini
        lines = generate_video_content(prompt)
        print(f"Generated lines: {lines}")

        # 2. Render MP4 locally
        output_mp4 = f"/tmp/{job_id}.mp4"
        render_mp4_frames(lines, output_mp4)
        print("MP4 rendered successfully.")

        # 3. Upload to Cloudflare R2
        file_key = f"videos/{job_id}.mp4"
        with open(output_mp4, "rb") as f:
            s3.upload_fileobj(f, CF_BUCKET_NAME, file_key, ExtraArgs={'ContentType': 'video/mp4'})

        # Construct public URL (or R2 public URL)
        video_url = f"https://pub-{CF_ACCOUNT_ID}.r2.dev/{file_key}" # Or custom domain if configured
        print(f"Uploaded successfully to R2: {video_url}")

        # 4. Mark job as completed
        update_job_status(job_id, "completed", video_url=video_url)
        print("Job completed and database updated!")

    except Exception as e:
        print(f"Error processing job: {str(e)}")
        update_job_status(job_id, "failed", error_msg=str(e))

if __name__ == "__main__":
    main()
