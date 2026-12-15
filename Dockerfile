FROM python:3.11

WORKDIR /app

COPY . .

RUN pip install --upgrade pip

ENV PORT=8080

CMD ["python", "app.py"]
