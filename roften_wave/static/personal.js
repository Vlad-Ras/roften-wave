"use strict";

const statusElement = document.querySelector("#personal-status");
const audioElement = document.querySelector("#personal-audio");
const startButton = document.querySelector("#personal-start");
const telegram = window.Telegram?.WebApp;

async function connect() {
    if (!telegram?.initData) {
        statusElement.textContent = "Открой личную станцию кнопкой «Слушать» в Telegram.";
        return;
    }
    telegram.ready();
    try {
        const response = await fetch("/personal/session", {
            method: "POST",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify({init_data: telegram.initData}),
        });
        if (!response.ok) {
            const error = await response.json();
            statusElement.textContent = error.detail || "Доступ к станции закрыт.";
            return;
        }
        statusElement.textContent = "Добавь треки в очередь через бота и нажми «Слушать».";
        startButton.hidden = false;
    } catch {
        statusElement.textContent = "Не удалось подключиться к станции.";
    }
}

startButton.addEventListener("click", async () => {
    audioElement.hidden = false;
    audioElement.src = "/personal/stream.mp3";
    try {
        await audioElement.play();
        statusElement.textContent = "Воспроизведение личной станции.";
    } catch {
        statusElement.textContent = "Проверь очередь, доступ к станции и другие открытые плееры.";
    }
});

audioElement.addEventListener("ended", () => {
    statusElement.textContent = "Поток остановлен. Продолжить можно кнопкой «Слушать».";
});

connect();
