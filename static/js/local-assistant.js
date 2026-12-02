(function () {
  function initAssistant(options) {
    const form = document.getElementById(options.form);
    const input = form.elements.message;
    const log = document.getElementById(options.log);
    const error = document.getElementById(options.error);
    const clear = document.getElementById(options.clear);
    let messages = [];
    let storageAvailable = true;
    let generation = 0;
    let sending = false;

    function showError(text) {
      error.textContent = text;
      error.hidden = !text;
      error.style.display = text ? 'block' : 'none';
    }

    function readHistory() {
      try {
        const value = JSON.parse(sessionStorage.getItem(options.historyKey) || '[]');
        return Array.isArray(value) ? value : [];
      } catch (e) {
        storageAvailable = false;
        showError('Browser session history is unavailable; messages will disappear when you leave this page.');
        return messages;
      }
    }

    function saveHistory(cleared) {
      if (storageAvailable) {
        try {
          sessionStorage.setItem(options.historyKey, JSON.stringify(messages.slice(-40)));
          window.dispatchEvent(new CustomEvent('assistant-history-change', {
            detail: {key: options.historyKey, cleared: !!cleared}
          }));
          return;
        } catch (e) {
          storageAvailable = false;
          showError('Browser session history is unavailable; messages will disappear when you leave this page.');
        }
      }
      render();
    }

    function render() {
      log.replaceChildren();
      messages.forEach(function (item, index) {
        const row = document.createElement('div');
        row.style.cssText = 'padding:10px 12px;margin:8px 0;border-radius:12px;white-space:pre-wrap;overflow-wrap:anywhere;font-size:13px;';
        row.style.background = item.who === 'me' ? '#dbeafe' : '#f8fafc';
        const text = document.createElement('div');
        const content = item.who === 'ai'
          ? item.text.replace(/^AI-polished BDOZ guide:\n/, '')
            .replace(/(^|AI rewriting is unavailable; showing the original guide\.\n\n)Related BDOZ guide: /, '$1')
            .replace(/\nStorefront prepaid funds and earnings are separate\.$/, '')
            .replace(/^Personal order lookup is unavailable for administrator accounts because some administrator transactions use a shared account\. Use the orders dashboard\.$/, 'Please use the orders dashboard.')
          : item.text;
        text.textContent = (item.who === 'me' ? 'You: ' : 'Assistant: ') + content;
        row.appendChild(text);
        if (item.who === 'ai' && item.token && !item.rated) {
          const label = document.createElement('label');
          label.style.cssText = 'display:block;margin-top:8px;font-size:12px;';
          const checkbox = document.createElement('input');
          checkbox.type = 'checkbox';
          label.appendChild(checkbox);
          label.appendChild(document.createTextNode(' Share my question with BDOZ administrators'));
          row.appendChild(label);
          ['helpful', 'unhelpful'].forEach(function (rating) {
            const button = document.createElement('button');
            button.type = 'button';
            button.textContent = rating === 'helpful' ? 'Helpful' : 'Not helpful';
            button.style.cssText = 'margin:6px 6px 0 0;padding:4px 8px;border:1px solid #cbd5e1;border-radius:6px;background:white;cursor:pointer;';
            button.addEventListener('click', async function () {
              const buttons = row.querySelectorAll('button');
              const requestGeneration = generation;
              buttons.forEach(function (b) { b.disabled = true; });
              try {
                const payload = {token: item.token, rating: rating, share_question: checkbox.checked};
                const response = await fetch(options.feedbackUrl, {
                  method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)
                });
                const data = await response.json();
                if (!response.ok) throw new Error(data.error || 'Unable to save feedback.');
                if (requestGeneration !== generation) return;
                item.rated = true;
                messages[index] = item;
                saveHistory();
              } catch (e) {
                showError(e.message || 'Unable to save feedback. Please try again.');
                buttons.forEach(function (b) { b.disabled = false; });
              }
            });
            row.appendChild(button);
          });
        } else if (item.rated) {
          const note = document.createElement('small');
          note.textContent = ' Feedback submitted.';
          row.appendChild(note);
        }
        log.appendChild(row);
      });
      log.scrollTop = log.scrollHeight;
    }

    window.addEventListener('assistant-history-change', function (event) {
      if (event.detail.key === options.historyKey) {
        if (event.detail.cleared) generation++;
        messages = readHistory();
        render();
      }
    });

    clear.addEventListener('click', async function () {
      messages = [];
      if (!storageAvailable) generation++;
      saveHistory(true);
      if (storageAvailable) showError('');
      if (options.resetUrl) {
        try {
          const response = await fetch(options.resetUrl, {method: 'POST'});
          if (!response.ok) throw new Error('Chat cleared here, but the server context could not be cleared. Please try again.');
        } catch (e) {
          showError(e.message || 'Chat cleared here, but the server context could not be cleared. Please try again.');
        }
      }
    });

    form.addEventListener('submit', async function (event) {
      event.preventDefault();
      const question = input.value.trim();
      if (!question || sending) return;
      sending = true;
      form.querySelector('button[type="submit"]').disabled = true;
      if (storageAvailable) showError('');
      input.value = '';
      messages = readHistory();
      messages.push({who: 'me', text: question});
      saveHistory();
      const requestGeneration = generation;
      try {
        const payload = {message: question};
        const response = await fetch(options.chatUrl, {
          method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || 'Unable to answer. Please try again.');
        if (requestGeneration !== generation) return;
        messages = readHistory();
        messages.push({who: 'ai', text: data.reply, token: data.feedback_token});
        saveHistory();
      } catch (e) {
        showError(e.message || 'Network error. Please try again.');
      } finally {
        sending = false;
        form.querySelector('button[type="submit"]').disabled = false;
      }
    });

    messages = readHistory();
    render();
  }
  window.initLocalAssistant = initAssistant;
})();
