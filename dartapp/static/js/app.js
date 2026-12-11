const startVueApp = () => {
            if (typeof Vue === 'undefined') {
                setTimeout(startVueApp, 50);
                return;
            }
            const { createApp, ref, computed, watch, onMounted } = Vue;
            createApp({
            setup() {
                const tab = ref('live');
                const navOpen = ref(false);
                const distributionMode = ref('balanced');
                const authUser = ref(null);
                const authError = ref('');
                const loginForm = ref({ username: '', password: '' });
                const users = ref([]);
                const accountForm = ref({ name: '', username: '', password: '', can_settings: true, can_tournament: true, can_manage_users: false });
                const profileForm = ref({ name: '', password: '' });
                const profileMessage = ref('');
                const tournaments = ref([]);
                const newTournamentName = ref('');
                const newTournamentMainName = ref('');
                const newTournamentSeason = ref('');
                const editingTournament = ref(null);
                const liveTournaments = ref([]);
                const selectedLiveTournamentId = ref(null);
                const boardTokenInput = ref('');
                const boardAuthError = ref('');
                const boardAuthorized = ref(false);
                const pairedDeviceAccess = ref(false);
                const boardTokenFromLink = ref('');
                const pairingClaim = ref('');
                const managerPairingClaim = ref('');
                const pairingDeviceToken = ref('');
                const pairingQr = ref('');
                const pairingStatus = ref('');
                const pairingClaimDeadline = ref(0);
                const pairingManagerError = ref('');
                const pairingTournamentId = ref('');
                const pairingBoard = ref('');
                let pairingPollTimer = null;
                let pairingCreating = false;
                const liveSubTab = ref('combi');
                const liveBracketType = ref('winnaars');
                const schemaBracketType = ref('winnaars');
                const manualBracketSize = ref(16);
                const playerDirectory = ref([]);
                const selectedDirectoryPlayer = ref('');
                const selectedPlayerProfile = ref(null);
                const selectedPlayerTournament = ref(null);
                const liveMatchDetail = ref(null);
                const finishedMatchDetail = ref(null);
                const selectedPouleDetail = ref(null);
                const state = ref({ tournament: { name: 'Toernooi', main_name: '', season: '' }, settings: { num_boards: 0, num_poules: 8, tournament_mode: 'poules_knockout', site_theme: 'professional', legs_poule: 3, legs_r32: 3, legs_r16: 3, legs_r8: 5, legs_qf: 5, legs_sf: 7, legs_final: 7, start_score: 501 }, boards: [], players: [], matches: [], standings: {}, hof: { by_avg: [], by_180s: [], by_hf: [] } });
                const connectionStatus = ref('connecting');
                const canOperate = computed(() => connectionStatus.value === 'live' || connectionStatus.value === 'polling');
                const connectionMessage = computed(() => ({
                    connecting: 'Verbinding met de toernooistand controleren…',
                    syncing: 'Verbinding hersteld; actuele toernooistand ophalen…',
                    reconnecting: 'Liveverbinding onderbroken. Opnieuw verbinden; scorebordacties zijn tijdelijk geblokkeerd.',
                    polling: 'Liveverbinding herstellen lukt nog niet. De stand wordt elke 5 seconden gecontroleerd.',
                    offline: 'Geen actuele serverstand beschikbaar. Controleer de verbinding; scorebordacties zijn geblokkeerd.'
                }[connectionStatus.value] || 'Verbinding met de toernooistand controleren…'));
                const form = ref({ num_poules: 8, tournament_mode: 'poules_knockout', site_theme: 'professional', legs_poule: 3, legs_r32: 3, legs_r16: 3, legs_r8: 5, legs_qf: 5, legs_sf: 7, legs_final: 7, start_score: 501 });
                const newPlayer = ref('');
                const selectedBoard = ref(null);
                const currentInput = ref('');
                const secondaryPerPoule = ref(1);
                const qualificationByPoule = ref({});
                const sendLosersToBracket = ref(true);
                const initialFormLoaded = ref(false);
                const isLockedBoard = ref(false);
                const selectedTheme = ref('professional');
                const syncRootClasses = () => {
                    const appRoot = document.getElementById('app');
                    if (!appRoot) return;
                    appRoot.classList.toggle('tablet-locked', isLockedBoard.value);
                    appRoot.classList.toggle('theme-professional', selectedTheme.value === 'professional');
                    appRoot.classList.toggle('theme-devil', selectedTheme.value === 'devil');
                    document.documentElement.classList.toggle('tablet-mode', isLockedBoard.value);
                    document.body.classList.toggle('tablet-mode', isLockedBoard.value);
                };
                watch(isLockedBoard, syncRootClasses, { immediate: true, flush: 'sync' });
                const applyTheme = (requestedTheme = selectedTheme.value) => {
                    const theme = requestedTheme === 'devil' ? 'devil' : 'professional';
                    selectedTheme.value = theme;
                    document.body.classList.toggle('theme-professional', theme === 'professional');
                    document.body.classList.toggle('theme-devil', theme === 'devil');
                    syncRootClasses();
                };

                const reopenTabletPairing = async () => {
                    if (pairingPollTimer) clearTimeout(pairingPollTimer);
                    pairingClaim.value = '';
                    pairingDeviceToken.value = '';
                    pairingQr.value = '';
                    boardAuthorized.value = false;
                    await startTabletPairing();
                };

                const syncQualificationByPoule = (settings) => {
                    let saved = {};
                    if (settings?.qualified_by_poule) {
                        try {
                            saved = JSON.parse(settings.qualified_by_poule);
                        } catch (error) {
                            saved = {};
                        }
                    }
                    const standings = state.value?.standings || {};
                    Object.entries(standings).forEach(([poule, players]) => {
                        const configured = Number(saved[poule] ?? saved[String(players.length)]);
                        qualificationByPoule.value[poule] = configured > 0
                            ? Math.min(players.length, configured)
                            : (players.length > 1 ? players.length - 1 : 1);
                    });
                };
                const drawModal = ref({ show: false, match: null, p1_name: '', p2_name: '' });
                const overrideModal = ref({ show: false, match: null, p1_legs: 0, p2_legs: 0, p1_avg: '', p2_avg: '', p1_180s: '', p2_180s: '', p1_hf: '', p2_hf: '' });

                let wsInstance = null;
                let wsReconnectTimer = null;
                let wsHeartbeatTimer = null;
                let wsHeartbeatTimeout = null;
                let statePollTimer = null;
                let stateLoadInFlight = false;
                let navigationReady = false;
                let handlingPopState = false;

                const appUrl = (nextTab, view = null, detailId = null) => {
                    const url = new URL(window.location.href);
                    if (nextTab) {
                        url.searchParams.set('tab', nextTab);
                    } else {
                        url.searchParams.delete('tab');
                    }
                    if (view === 'poule-detail' && detailId) {
                        url.searchParams.set('poule', detailId);
                    } else {
                        url.searchParams.delete('poule');
                    }
                    return url.href;
                };

                const pushAppNavigation = (view = 'tab', detailId = null) => {
                    if (!navigationReady || handlingPopState) return;
                    history.pushState(
                        { app: true, view, tab: tab.value, detailId },
                        '',
                        appUrl(tab.value, view, detailId)
                    );
                };

                const closeOpenDetails = () => {
                    liveMatchDetail.value = null;
                    finishedMatchDetail.value = null;
                    selectedPouleDetail.value = null;
                    selectedPlayerProfile.value = null;
                    selectedPlayerTournament.value = null;
                };

                const hasActiveBoardMatch = () => Boolean(
                    boardAuthorized.value &&
                    isLockedBoard.value &&
                    selectedBoard.value &&
                    state.value.matches.some(match =>
                        Number(match.board) === Number(selectedBoard.value) &&
                        match.status === 'active'
                    )
                );

                watch(tab, (nextTab, previousTab) => {
                    if (nextTab !== 'tablet' && hasActiveBoardMatch()) {
                        handlingPopState = true;
                        tab.value = 'tablet';
                        handlingPopState = false;
                        history.replaceState(
                            { app: true, view: 'tab', tab: 'tablet', detailId: null },
                            '',
                            appUrl('tablet')
                        );
                        return;
                    }
                    if (nextTab !== previousTab) {
                        closeOpenDetails();
                        pushAppNavigation();
                    }
                    if (nextTab !== 'tablet') {
                        boardTokenInput.value = '';
                        boardAuthError.value = '';
                    }
                    if (nextTab === 'tablet') {
                        loadBoardAuth();
                    }
                    if (nextTab === 'tablet' && selectedBoard.value) {
                        isLockedBoard.value = true;
                        document.documentElement.classList.add('tablet-mode');
                        document.body.classList.add('tablet-mode');
                    } else if (nextTab !== 'tablet') {
                        isLockedBoard.value = false;
                        document.documentElement.classList.remove('tablet-mode');
                        document.body.classList.remove('tablet-mode');
                    }
                }, { flush: 'sync' });

                const renderHallOfFame = (hof) => {
                    const renderList = (containerId, players, valueKey, formatValue) => {
                        const container = document.getElementById(containerId);
                        if (!container) return;
                        container.replaceChildren();
                        (Array.isArray(players) ? players : []).forEach((player, index) => {
                            const row = document.createElement('div');
                            row.className = index === 0
                                ? 'flex justify-between items-center p-3 rounded-2xl border text-sm bg-red-950/40 border-red-600 text-white font-black'
                                : 'flex justify-between items-center p-3 rounded-2xl border text-sm bg-black/60 border-zinc-800 text-zinc-300 font-bold';

                            const identity = document.createElement('div');
                            identity.className = 'flex items-center gap-3 truncate';
                            const rank = document.createElement('span');
                            rank.className = index === 0
                                ? 'w-6 h-6 rounded-full flex items-center justify-center text-xs flex-shrink-0 bg-red-600 text-white font-black'
                                : 'w-6 h-6 rounded-full flex items-center justify-center text-xs flex-shrink-0 bg-zinc-800 text-zinc-400';
                            rank.textContent = String(index + 1);
                            const name = document.createElement('span');
                            name.className = 'truncate';
                            name.textContent = player.name;
                            identity.append(rank, name);

                            const value = document.createElement('span');
                            value.className = 'font-mono text-base font-black text-white';
                            value.textContent = formatValue(player[valueKey]);
                            row.append(identity, value);
                            container.appendChild(row);
                        });
                    };
                    renderList('hof-by-avg', hof?.by_avg, 'avg', value => Number(value || 0).toFixed(1));
                    renderList('hof-by-180', hof?.by_180s, 's180', value => String(value || 0));
                    renderList('hof-by-hf', hof?.by_hf, 'hf', value => Number(value || 0) > 0 ? String(value) : '-');
                };

                const loadState = async () => {
                    if (stateLoadInFlight) return false;
                    stateLoadInFlight = true;
                    const controller = new AbortController();
                    const timeoutId = window.setTimeout(() => controller.abort(), 8000);
                    try {
                        const activeTournamentId = tab.value === 'setup' && authUser.value
                            ? authUser.value.active_tournament_id
                            : null;
                        const tourId = activeTournamentId || selectedLiveTournamentId.value || (state.value && state.value.tournament_id) || '';
                        const stateUrl = tourId ? `/api/state?tournament_id=${tourId}` : '/api/state';
                        const res = await fetch(stateUrl, { signal: controller.signal });
                        if (!res.ok) throw new Error(`Toernooistand ophalen mislukt (${res.status}).`);
                        const data = await res.json();
                        if (!data || !data.settings) throw new Error('De server gaf geen geldige toernooistand terug.');
                        data.hof = {
                            by_avg: Array.isArray(data.hof?.by_avg) ? data.hof.by_avg : [],
                            by_180s: Array.isArray(data.hof?.by_180s) ? data.hof.by_180s : [],
                            by_hf: Array.isArray(data.hof?.by_hf) ? data.hof.by_hf : []
                        };
                        const hasLocalThemePreview = tab.value === 'setup'
                            && form.value.site_theme !== state.value.settings?.site_theme;
                        state.value = data;
                        Vue.nextTick(() => renderHallOfFame(data.hof));
                        syncQualificationByPoule(data.settings);
                        if (liveMatchDetail.value) {
                            liveMatchDetail.value = data.matches.find(
                                match => match.id === liveMatchDetail.value.id
                            ) || null;
                        }
                        if (tab.value !== 'setup' || !initialFormLoaded.value) {
                            form.value = { ...data.settings };
                            initialFormLoaded.value = true;
                            applyTheme(data.settings.site_theme);
                        } else if (!hasLocalThemePreview) {
                            form.value.site_theme = data.settings.site_theme;
                            applyTheme(data.settings.site_theme);
                        }
                        if (selectedPlayerProfile.value && tab.value === 'players') {
                            refreshPlayerProfile(selectedPlayerProfile.value.player.id);
                        }
                        connectionStatus.value = wsInstance && wsInstance.readyState === 1 ? 'live' : 'polling';
                        return true;
                    } catch (err) {
                        connectionStatus.value = 'offline';
                        return false;
                    } finally {
                        window.clearTimeout(timeoutId);
                        stateLoadInFlight = false;
                    }
                };

                const scheduleWsReconnect = (ws = null) => {
                    if (ws && wsInstance !== ws) return;
                    connectionStatus.value = 'reconnecting';
                    if (wsReconnectTimer) return;
                    wsReconnectTimer = window.setTimeout(() => {
                        wsReconnectTimer = null;
                        setupWs();
                    }, 2000);
                };

                const setupWs = () => {
                    try {
                        if (wsReconnectTimer) {
                            clearTimeout(wsReconnectTimer);
                            wsReconnectTimer = null;
                        }
                        if (wsInstance) {
                            const previous = wsInstance;
                            wsInstance = null;
                            try { previous.close(); } catch(e) {}
                        }
                        if (wsHeartbeatTimer) {
                            clearInterval(wsHeartbeatTimer);
                            wsHeartbeatTimer = null;
                        }
                        if (wsHeartbeatTimeout) {
                            clearTimeout(wsHeartbeatTimeout);
                            wsHeartbeatTimeout = null;
                        }
                        const wsProto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
                        const activeTournamentId = tab.value === 'setup' && authUser.value
                            ? authUser.value.active_tournament_id
                            : null;
                        const tourId = activeTournamentId || selectedLiveTournamentId.value || (state.value && state.value.tournament_id) || '';
                        const wsUrl = `${wsProto}//${window.location.host}/ws${tourId ? '?tournament_id=' + tourId : ''}`;
                        const ws = new WebSocket(wsUrl);
                        wsInstance = ws;
                        ws.onopen = () => {
                            if (wsInstance !== ws) return;
                            connectionStatus.value = 'syncing';
                            loadState();
                            wsHeartbeatTimer = window.setInterval(() => {
                                if (wsInstance !== ws || ws.readyState !== WebSocket.OPEN) return;
                                try {
                                    ws.send('PING');
                                    if (wsHeartbeatTimeout) clearTimeout(wsHeartbeatTimeout);
                                    wsHeartbeatTimeout = window.setTimeout(() => {
                                        if (wsInstance === ws) ws.close();
                                    }, 10000);
                                } catch (error) {
                                    ws.close();
                                }
                            }, 15000);
                        };
                        ws.onmessage = (e) => {
                            const msg = JSON.parse(e.data);
                            if (msg.type === 'PONG') {
                                if (wsHeartbeatTimeout) {
                                    clearTimeout(wsHeartbeatTimeout);
                                    wsHeartbeatTimeout = null;
                                }
                                return;
                            }
                            const expectedTournamentId = tab.value === 'setup' && authUser.value
                                ? authUser.value.active_tournament_id
                                : selectedLiveTournamentId.value;
                            if (msg.type === 'STATE_UPDATE' && msg.data &&
                                (!expectedTournamentId || msg.data.tournament_id === expectedTournamentId)) {
                                const hasLocalThemePreview = tab.value === 'setup'
                                    && form.value.site_theme !== state.value.settings?.site_theme;
                                msg.data.hof = {
                                    by_avg: Array.isArray(msg.data.hof?.by_avg) ? msg.data.hof.by_avg : [],
                                    by_180s: Array.isArray(msg.data.hof?.by_180s) ? msg.data.hof.by_180s : [],
                                    by_hf: Array.isArray(msg.data.hof?.by_hf) ? msg.data.hof.by_hf : []
                                };
                                state.value = msg.data;
                                Vue.nextTick(() => renderHallOfFame(msg.data.hof));
                                syncQualificationByPoule(msg.data.settings);
                                if (liveMatchDetail.value) {
                                    liveMatchDetail.value = msg.data.matches.find(
                                        match => match.id === liveMatchDetail.value.id
                                    ) || null;
                                }
                                if (tab.value !== 'setup') {
                                    form.value = { ...msg.data.settings };
                                    applyTheme(msg.data.settings.site_theme);
                                } else if (!hasLocalThemePreview) {
                                    form.value.site_theme = msg.data.settings.site_theme;
                                    applyTheme(msg.data.settings.site_theme);
                                }
                                connectionStatus.value = 'live';
                            }
                        };
                        ws.onclose = () => {
                            if (wsHeartbeatTimer) {
                                clearInterval(wsHeartbeatTimer);
                                wsHeartbeatTimer = null;
                            }
                            if (wsHeartbeatTimeout) {
                                clearTimeout(wsHeartbeatTimeout);
                                wsHeartbeatTimeout = null;
                            }
                            scheduleWsReconnect(ws);
                        };
                        ws.onerror = () => {
                            if (wsInstance === ws) {
                                connectionStatus.value = 'reconnecting';
                                ws.close();
                            }
                        };
                    } catch(err) {
                        scheduleWsReconnect();
                    }
                };

                const saveBoardToStorage = () => {
                    if (selectedBoard.value) {
                        localStorage.setItem('darts_saved_board', selectedBoard.value);
                        const url = new URL(window.location.href);
                        url.searchParams.set('board', selectedBoard.value);
                        history.replaceState(history.state, '', url.href);
                    } else {
                        localStorage.removeItem('darts_saved_board');
                        const url = new URL(window.location.href);
                        url.searchParams.delete('board');
                        history.replaceState(history.state, '', url.href);
                    }
                };
                watch(selectedBoard, (board) => {
                    isLockedBoard.value = tab.value === 'tablet' && Boolean(board);
                });

                const requestTabletAccess = () => {
                    navOpen.value = false;
                    if (tab.value === 'tablet') return;
                    tab.value = 'tablet';
                };

                const startTabletPairing = async () => {
                    if (pairingDeviceToken.value || pairingCreating) return;
                    pairingCreating = true;
                    pairingStatus.value = 'Een veilige koppelcode wordt aangemaakt…';
                    try {
                        const response = await fetch('/api/tablet/pairing-claim', { method: 'POST' });
                        const data = await response.json();
                        if (!response.ok) throw new Error(data.error || 'Koppel-QR maken mislukt.');
                        pairingClaim.value = data.claim;
                        pairingDeviceToken.value = data.device_token;
                        pairingQr.value = `data:image/svg+xml;base64,${btoa(data.qr_svg)}`;
                        pairingClaimDeadline.value = Number(data.expires_at) * 1000;
                        pairingStatus.value = 'Wacht op de beheerder die deze code scant…';
                        pollTabletPairing();
                    } catch (error) {
                        pairingStatus.value = error.message || 'Koppel-QR maken mislukt.';
                    } finally {
                        pairingCreating = false;
                    }
                };

                const pollTabletPairing = async () => {
                    if (pairingPollTimer) clearTimeout(pairingPollTimer);
                    if (!pairingClaim.value || !pairingDeviceToken.value) return;
                    try {
                        const response = await fetch('/api/tablet/pairing-status', {
                            method: 'POST',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({
                                claim: pairingClaim.value,
                                device_token: pairingDeviceToken.value
                            })
                        });
                        const data = await response.json();
                        if (response.ok && data.paired) {
                            pairingStatus.value = `Gekoppeld aan baan ${data.board}.`;
                            selectedLiveTournamentId.value = Number(data.tournament_id);
                            selectedBoard.value = Number(data.board);
                            isLockedBoard.value = true;
                            localStorage.setItem('darts_saved_board', String(data.board));
                            boardAuthorized.value = true;
                            pairedDeviceAccess.value = true;
                            pairingClaim.value = '';
                            pairingDeviceToken.value = '';
                            pairingQr.value = '';
                            await loadState();
                            return;
                        }
                        if (!response.ok) {
                            pairingStatus.value = data.error || 'Koppelen mislukt.';
                            pairingDeviceToken.value = '';
                            pairingQr.value = '';
                            return;
                        }
                    } catch (error) {
                        pairingStatus.value = 'Verbinding herstellen…';
                    }
                    if (Date.now() >= pairingClaimDeadline.value) {
                        pairingStatus.value = 'Deze QR-code is verlopen. Maak een nieuwe QR-code.';
                        pairingDeviceToken.value = '';
                        pairingQr.value = '';
                        return;
                    }
                    pairingPollTimer = setTimeout(pollTabletPairing, 1500);
                };

                const submitTabletPairing = async () => {
                    pairingManagerError.value = '';
                    if (!authUser.value || !authUser.value.can_tournament) {
                        pairingManagerError.value = 'Log in met toernooibeheerdersrechten om deze tablet te koppelen.';
                        return;
                    }
                    try {
                        const pairRequest = (replaceExisting = false) => fetch('/api/tablet/pair', {
                            method: 'POST',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({
                                claim: managerPairingClaim.value,
                                tournament_id: pairingTournamentId.value,
                                board: pairingBoard.value,
                                replace_existing: replaceExisting
                            })
                        });
                        let response = await pairRequest();
                        let data = await response.json();
                        if (!response.ok && data.replace_existing_required &&
                            confirm(`Baan ${pairingBoard.value} is al gekoppeld. Vervang die tablet? Dit lukt niet als er op die baan een wedstrijd is begonnen.`)) {
                            response = await pairRequest(true);
                            data = await response.json();
                        }
                        if (!response.ok) throw new Error(data.error || 'Tablet koppelen mislukt.');
                        managerPairingClaim.value = '';
                        pairingManagerError.value = '';
                        const cleanUrl = new URL(window.location.href);
                        cleanUrl.hash = '';
                        history.replaceState(history.state, '', cleanUrl.href);
                        await loadTournaments();
                        if (Number(authUser.value.active_tournament_id) === Number(data.tournament_id)) {
                            await loadState();
                        }
                    } catch (error) {
                        pairingManagerError.value = error.message || 'Tablet koppelen mislukt.';
                    }
                };

                const dismissPairingPrompt = () => {
                    managerPairingClaim.value = '';
                    pairingManagerError.value = '';
                    const cleanUrl = new URL(window.location.href);
                    cleanUrl.hash = '';
                    history.replaceState(history.state, '', cleanUrl.href);
                };

                const saveSettings = async () => {
                    const tourId = state.value && state.value.tournament_id ? state.value.tournament_id : '';
                    const params = new URLSearchParams({
                        num_poules: String(form.value.num_poules),
                        legs_poule: String(form.value.legs_poule),
                        legs_r32: String(form.value.legs_r32),
                        legs_r16: String(form.value.legs_r16),
                        legs_r8: String(form.value.legs_r8),
                        legs_qf: String(form.value.legs_qf),
                        legs_sf: String(form.value.legs_sf),
                        legs_final: String(form.value.legs_final),
                        start_score: String(form.value.start_score),
                        tournament_mode: form.value.tournament_mode,
                        site_theme: form.value.site_theme
                    });
                    if (tourId) params.set('tournament_id', String(tourId));
                    try {
                        const res = await fetch(`/api/settings?${params.toString()}`, { method: 'POST' });
                        const data = await res.json();
                        if (!res.ok) {
                            alert(data.error || 'Configuratie opslaan mislukt.');
                            return;
                        }
                        initialFormLoaded.value = false;
                        await loadState();
                        alert("Toernooi-instellingen opgeslagen.");
                    } catch (error) {
                        alert('Configuratie opslaan mislukt. Controleer de verbinding en probeer het opnieuw.');
                    }
                };

                const loadAuth = async () => {
                    const res = await fetch('/api/auth/me');
                    const data = await res.json();
                    authUser.value = data.authenticated ? data.user : null;
                    if (authUser.value) {
                        profileForm.value.name = authUser.value.name || '';
                        await loadTournaments();
                        if (!pairingTournamentId.value) {
                            pairingTournamentId.value = String(authUser.value.active_tournament_id || '');
                        }
                        if (authUser.value.can_manage_users) loadUsers();
                    } else if (tab.value === 'schema' || tab.value === 'profile') {
                        tab.value = 'setup';
                    }
                    if (tab.value === 'tablet' && !boardTokenFromLink.value) await loadBoardAuth();
                };

                const boardTournamentId = () => Number(
                    selectedLiveTournamentId.value
                    || (state.value && state.value.tournament_id)
                    || 0
                );

                const loadBoardAuth = async () => {
                    try {
                        const res = await fetch('/api/board-auth');
                        const data = await res.json();
                        const authenticatedTournamentId = Number(data.tournament_id);
                        if (authenticatedTournamentId > 0) {
                            selectedLiveTournamentId.value = authenticatedTournamentId;
                            if (data.paired_device && Number(data.board) > 0) {
                                selectedBoard.value = Number(data.board);
                                isLockedBoard.value = true;
                                localStorage.setItem('darts_saved_board', String(data.board));
                            }
                            if (!state.value || Number(state.value.tournament_id) !== authenticatedTournamentId) {
                                await loadState();
                            }
                        }
                        boardAuthorized.value = Boolean(res.ok && (data.paired_device || data.legacy_access));
                        pairedDeviceAccess.value = Boolean(res.ok && data.paired_device);
                        if (!boardAuthorized.value && tab.value === 'tablet' && !pairingClaim.value) {
                            await startTabletPairing();
                        }
                    } catch (error) {
                        boardAuthorized.value = false;
                    }
                };

                const authenticateBoard = async (token = boardTokenInput.value, resolveTournamentFromToken = false) => {
                    boardAuthError.value = '';
                    const tournamentId = boardTournamentId();
                    try {
                        const res = await fetch('/api/board-auth', {
                            method: 'POST',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({
                                tournament_id: resolveTournamentFromToken ? null : (tournamentId || null),
                                token
                            })
                        });
                        const data = await res.json();
                        if (!res.ok) {
                            boardAuthError.value = data.error || 'Scorebord ontgrendelen mislukt.';
                            return;
                        }
                        selectedLiveTournamentId.value = Number(data.tournament_id);
                        await loadState();
                        boardTokenInput.value = '';
                        boardAuthorized.value = true;
                    } catch (error) {
                        boardAuthError.value = 'Scorebord ontgrendelen mislukt. Controleer de verbinding.';
                    }
                };

                const logoutBoard = async () => {
                    await fetch('/api/board-auth/logout', { method: 'POST' });
                    boardAuthorized.value = false;
                    boardTokenInput.value = '';
                };

                const loadTournaments = async () => {
                    const res = await fetch('/api/tournaments');
                    if (res.ok) tournaments.value = (await res.json()).tournaments;
                };

                const loadLiveTournaments = async () => {
                    const res = await fetch('/api/live-tournaments');
                    if (res.ok) {
                        const data = await res.json();
                        liveTournaments.value = data.tournaments || [];
                        if (selectedLiveTournamentId.value && !liveTournaments.value.some(t => t.id === selectedLiveTournamentId.value)) {
                            selectedLiveTournamentId.value = null;
                        }
                    }
                };

                const loadPlayerDirectory = async () => {
                    const res = await fetch('/api/player-directory');
                    if (res.ok) playerDirectory.value = (await res.json()).players || [];
                };

                const loadPlayerProfile = async (playerId) => {
                    tab.value = 'players';
                    const res = await fetch(`/api/player-directory/${playerId}`);
                    if (!res.ok) { alert((await res.json()).error || 'Spelerprofiel laden mislukt.'); return; }
                    selectedPlayerProfile.value = await res.json();
                    selectedPlayerTournament.value = null;
                    pushAppNavigation('player-profile', playerId);
                };

                const refreshPlayerProfile = async (playerId) => {
                    const res = await fetch(`/api/player-directory/${playerId}`);
                    if (res.ok) selectedPlayerProfile.value = await res.json();
                };

                const openPlayerProfileByName = async (name) => {
                    if (!name || ['TBD', 'BYE'].includes(name) || name.startsWith('Winnaar #') || name.startsWith('Verliezer #')) return;
                    let player = playerDirectory.value.find(item => item.name === name);
                    if (!player) {
                        const res = await fetch(`/api/player-directory/by-name/${encodeURIComponent(name)}`);
                        if (res.ok) {
                            player = await res.json();
                            if (!playerDirectory.value.some(item => item.id === player.id)) {
                                playerDirectory.value = [...playerDirectory.value, player].sort(
                                    (left, right) => left.name.localeCompare(right.name)
                                );
                            }
                        }
                    }
                    if (player) await loadPlayerProfile(player.id);
                };

                const openFinishedMatch = (match) => {
                    if (match && match.status === 'finished') finishedMatchDetail.value = match;
                };

                const closeFinishedMatch = () => {
                    finishedMatchDetail.value = null;
                };

                const selectLiveTournament = async () => {
                    await loadState();
                    await loadBoardAuth();
                    setupWs();
                };

                const openLiveMatch = (match) => {
                    liveMatchDetail.value = match;
                    pushAppNavigation('live-match', match.id);
                };

                const closeLiveMatch = () => {
                    if (history.state && history.state.app && history.state.view === 'live-match') {
                        history.back();
                    } else {
                        liveMatchDetail.value = null;
                    }
                };

                const closePlayerProfile = () => {
                    if (history.state && history.state.app && history.state.view === 'player-profile') {
                        history.back();
                    } else {
                        selectedPlayerProfile.value = null;
                        selectedPlayerTournament.value = null;
                    }
                };

                const selectTournament = async (id) => {
                    const res = await fetch(`/api/tournaments/${id}/select`, { method: 'POST' });
                    if (!res.ok) { alert((await res.json()).error || 'Toernooi openen mislukt.'); return; }
                    initialFormLoaded.value = false;
                    await loadAuth();
                    await loadState();
                    setupWs();
                };

                const createTournament = async () => {
                    tab.value = 'setup';
                    const name = newTournamentName.value.trim();
                    if (!name) return;
                    try {
                        const res = await fetch('/api/tournaments', {
                            method: 'POST', headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify({ name, main_name: newTournamentMainName.value, season: newTournamentSeason.value })
                        });
                        const data = await res.json();
                        if (!res.ok) { alert(data.error || 'Toernooi maken mislukt.'); return; }
                        initialFormLoaded.value = false;
                        newTournamentName.value = '';
                        newTournamentMainName.value = '';
                        newTournamentSeason.value = '';
                        await loadTournaments();
                        await loadAuth();
                        await loadState();
                        setupWs();
                        tab.value = 'setup';
                    } catch (error) {
                        alert('Toernooi maken mislukt. Controleer de verbinding en probeer het opnieuw.');
                    }
                };

                const editTournament = (tournament) => {
                    editingTournament.value = { ...tournament, main_name: tournament.main_name || '', season: tournament.season || '' };
                };

                const saveTournament = async () => {
                    const tournament = editingTournament.value;
                    const res = await fetch(`/api/tournaments/${tournament.id}`, {
                        method: 'PATCH', headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(tournament)
                    });
                    const data = await res.json();
                    if (!res.ok) { alert(data.error || 'Toernooi opslaan mislukt.'); return; }
                    editingTournament.value = null;
                    await loadTournaments();
                    await loadAuth();
                    await loadState();
                };

                const deleteTournament = async (tournament) => {
                    if (!confirm(`Weet je zeker dat je "${tournament.name}" definitief wilt verwijderen? Alle spelers, wedstrijden en scores van dit toernooi verdwijnen ook.`)) return;
                    const res = await fetch(`/api/tournaments/${tournament.id}`, { method: 'DELETE' });
                    const data = await res.json();
                    if (!res.ok) { alert(data.error || 'Toernooi verwijderen mislukt.'); return; }
                    editingTournament.value = null;
                    await loadAuth();
                    await loadTournaments();
                    await loadState();
                    await loadLiveTournaments();
                };

                const saveProfile = async () => {
                    const res = await fetch('/api/auth/profile', {
                        method: 'PATCH', headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(profileForm.value)
                    });
                    const data = await res.json();
                    if (!res.ok) { alert(data.error || 'Profiel opslaan mislukt.'); return; }
                    profileForm.value.password = '';
                    profileMessage.value = 'Profiel opgeslagen.';
                    await loadAuth();
                };

                const login = async () => {
                    authError.value = '';
                    const res = await fetch('/api/auth/login', {
                        method: 'POST', headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(loginForm.value)
                    });
                    const data = await res.json();
                    if (!res.ok) {
                        authError.value = data.error || 'Inloggen mislukt.';
                        return;
                    }
                    loginForm.value.password = '';
                    await loadAuth();
                };

                const logout = async () => {
                    await fetch('/api/auth/logout', { method: 'POST' });
                    authUser.value = null;
                    users.value = [];
                    tab.value = 'setup';
                    navOpen.value = false;
                    await loadBoardAuth();
                };

                const loadUsers = async () => {
                    const res = await fetch('/api/auth/users');
                    if (res.ok) users.value = (await res.json()).users;
                };

                const createAccount = async () => {
                    const res = await fetch('/api/auth/users', {
                        method: 'POST', headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(accountForm.value)
                    });
                    const data = await res.json();
                    if (!res.ok) { alert(data.error || 'Account maken mislukt.'); return; }
                    accountForm.value = { name: '', username: '', password: '', can_settings: true, can_tournament: true, can_manage_users: false };
                    loadUsers();
                };

                const updateAccount = async (account, field, value) => {
                    const res = await fetch(`/api/auth/users/${account.id}`, {
                        method: 'PATCH', headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ [field]: value })
                    });
                    if (!res.ok) { alert((await res.json()).error || 'Recht wijzigen mislukt.'); loadUsers(); }
                    else account[field] = value;
                };

                const applyPreset = async (poules, legsPoule) => {
                    form.value.num_poules = poules;
                    form.value.legs_poule = legsPoule;
                    await saveSettings();
                };

                const addPlayer = async () => {
                    const playerName = newPlayer.value.trim() || selectedDirectoryPlayer.value.trim();
                    if (!playerName) return;
                    const res = await fetch(`/api/player?name=${encodeURIComponent(playerName)}`, { method: 'POST' });
                    if (!res.ok) { alert((await res.json()).error || 'Speler toevoegen mislukt.'); return; }
                    newPlayer.value = '';
                    selectedDirectoryPlayer.value = '';
                    loadState();
                    loadPlayerDirectory();
                };

                const deletePlayer = async (name) => {
                    await fetch(`/api/player/${encodeURIComponent(name)}`, { method: 'DELETE' });
                    loadState();
                };

                const updatePlayerPoule = async (name, poule) => {
                    const res = await fetch('/api/player-poule', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ name: name, poule: poule })
                    });
                    const data = await res.json();
                    if (!res.ok) {
                        alert(data.error || 'Poule wijzigen mislukt.');
                    }
                    await loadState();
                };

                const updatePlayerSeed = async (name, seeded) => {
                    const res = await fetch('/api/player-seed', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ name, seeded })
                    });
                    const data = await res.json();
                    if (!res.ok) {
                        alert(data.error || 'Seed opslaan mislukt.');
                    }
                    await loadState();
                };

                const clearDatabase = async () => {
                    if (confirm("WAARSCHUWING: Weet u zeker dat u de gehele database wilt wissen?\n\nAlle spelers, wedstrijden en beurten worden permanent verwijderd en de toernooistatus wordt gereset.")) {
                        await fetch('/api/clear-db', { method: 'POST' });
                        tab.value = 'instellingen';
                        loadState();
                        alert("Database is succesvol gewist.");
                    }
                };

                const startPoules = async () => {
                    if (confirm("Weet u zeker dat u de loting wilt uitvoeren en de poulefase wilt starten?")) {
                        const res = await fetch(`/api/start-poules?distribution_mode=${distributionMode.value}`, { method: 'POST' });
                        const data = await res.json();
                        if (data.error) {
                            alert(data.error);
                            return;
                        }
                        tab.value = 'schema';
                        loadState();
                    }
                };

                const startKnockoutDirect = async () => {
                    const res = await fetch('/api/start-knockout-direct', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            participant_count: manualBracketSize.value,
                            blank: false
                        })
                    });
                    const data = await res.json();
                    if (!res.ok || data.error) {
                        alert(data.error || 'Het knock-outtoernooi kon niet worden gestart.');
                        return;
                    }
                    tab.value = 'schema';
                    liveSubTab.value = 'brackets';
                    await loadState();
                };

                const createEmptyBracket = async (bracketType = 'both') => {
                    const bracketLabel = bracketType === 'verliezers' ? 'B-verliezersboom' : 'A/B-knock-outbracket';
                    if (!confirm(`Een leeg ${bracketLabel} maken vanaf ${manualBracketSize.value} deelnemers?`)) return;
                    const res = await fetch('/api/rebuild-bracket', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            participant_count: manualBracketSize.value,
                            blank: true,
                            bracket_type: bracketType
                        })
                    });
                    const data = await res.json();
                    if (!res.ok || data.error) {
                        alert(data.error || 'Het lege bracket kon niet worden gemaakt.');
                        return;
                    }
                    tab.value = 'schema';
                    liveSubTab.value = 'brackets';
                    await loadState();
                };

                const adjustExistingBracket = async (bracketType = 'both') => {
                    const bracketLabel = bracketType === 'verliezers'
                        ? 'B-verliezersboom'
                        : bracketType === 'winnaars'
                            ? 'A-winnaarsboom'
                            : 'A/B-bracket';
                    if (!confirm(`Het bestaande ${bracketLabel} aanpassen naar ${manualBracketSize.value} deelnemers? Niet gespeelde wedstrijden worden opnieuw ingedeeld.`)) return;
                    const res = await fetch('/api/rebuild-bracket', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            participant_count: manualBracketSize.value,
                            blank: false,
                            bracket_type: bracketType
                        })
                    });
                    const data = await res.json();
                    if (!res.ok || data.error) {
                        alert(data.error || 'Het bracket kon niet worden aangepast.');
                        return;
                    }
                    await loadState();
                };

                const simPoules = async () => {
                    if (confirm("Weet u zeker dat u alle resterende poulewedstrijden wilt simuleren?")) {
                        await fetch('/api/simulate-poules', { method: 'POST' });
                        loadState();
                    }
                };

                const setPouleFormat = async (poule, bestOf) => {
                    const res = await fetch(`/api/poule-format?poule=${encodeURIComponent(poule)}&best_of=${encodeURIComponent(bestOf)}`, { method: 'POST' });
                    const data = await res.json();
                    if (!res.ok) {
                        alert(data.error || 'Pouleformat wijzigen mislukt.');
                        return;
                    }
                    await loadState();
                };

                const setPouleQualification = async (poule, qualified) => {
                    const count = Math.max(1, Number(qualified) || 1);
                    qualificationByPoule.value[poule] = count;
                    const res = await fetch(`/api/poule-qualification?poule=${encodeURIComponent(poule)}&qualified=${count}`, { method: 'POST' });
                    const data = await res.json();
                    if (!res.ok) {
                        alert(data.error || 'Aantal doorgangers wijzigen mislukt.');
                        await loadState();
                        return;
                    }
                    await loadState();
                };

                const setRoundFormat = async (stage, bestOf) => {
                    const res = await fetch(`/api/round-format?stage=${encodeURIComponent(stage)}&best_of=${encodeURIComponent(bestOf)}`, { method: 'POST' });
                    const data = await res.json();
                    if (!res.ok) {
                        alert(data.error || 'Knock-outronde wijzigen mislukt.');
                        return;
                    }
                    await loadState();
                };

                const setMatchFormat = async (matchId, bestOf) => {
                    const res = await fetch(`/api/match-format?match_id=${encodeURIComponent(matchId)}&best_of=${encodeURIComponent(bestOf)}`, { method: 'POST' });
                    const data = await res.json();
                    if (!res.ok) {
                        alert(data.error || 'Wedstrijdformat wijzigen mislukt.');
                        return;
                    }
                    await loadState();
                };

                const startKnockout = async () => {
                    const qualified = Math.max(1, Number(qualifiedPerPoule.value) || 1);
                    const sendLosers = sendLosersToBracket.value;
                    const unfinished = state.value.matches.filter(m => m.stage === 'Poule' && m.status !== 'finished').length;
                    if (unfinished > 0) {
                        alert('Alle poulewedstrijden moeten eerst zijn uitgespeeld.');
                        return;
                    }
                    const qualificationParams = new URLSearchParams({
                        qualified_per_poule: String(qualified),
                        send_losers: sendLosers ? '1' : '0',
                        qualified_by_poule: JSON.stringify(qualificationByPoule.value),
                    });
                    const res = await fetch(`/api/start-knockout?${qualificationParams.toString()}`, { method: 'POST' });
                    const data = await res.json();
                    if (!res.ok || data.error) {
                        alert(data.error || 'Het knock-outtoernooi maken mislukt.');
                        return;
                    }
                    tab.value = 'schema';
                    liveSubTab.value = 'brackets';
                    await loadState();
                };

                const confirmKnockout = async () => {
                    const res = await fetch('/api/confirm-knockout', { method: 'POST' });
                    const data = await res.json();
                    if (!res.ok || data.error) {
                        alert(data.error || 'Knock-outfase starten mislukt.');
                        return;
                    }
                    tab.value = 'schema';
                    liveSubTab.value = 'brackets';
                    await loadState();
                };

                const simKnockout = async () => {
                    await fetch('/api/simulate-knockout-round', { method: 'POST' });
                    loadState();
                };

                const simTournament = async () => {
                    if (!confirm('Wilt u de complete knock-outfase automatisch simuleren?')) return;
                    const res = await fetch('/api/simulate-tournament', { method: 'POST' });
                    const data = await res.json();
                    if (!res.ok || data.error) {
                        alert(data.error || 'Volledige simulatie mislukt.');
                        return;
                    }
                    await loadState();
                };

                const forceAssignBoards = async () => {
                    await fetch('/api/assign-boards', { method: 'POST' });
                    loadState();
                };

                const openDrawModal = (m) => {
                    if (!canEditDraw(m)) return;
                    drawModal.value = {
                        show: true,
                        match: m,
                        p1_name: m.p1_name || '',
                        p2_name: m.p2_name || ''
                    };
                };

                const canEditDraw = (m) => {
                    if (!m || m.status === 'finished' || !['setup', 'poules', 'knockout'].includes(state.value.settings.status)) return false;
                    return m.poule === 'Knockout' || m.stage === 'Knockout';
                };

                const swapDrawPlayers = () => {
                    const temp = drawModal.value.p1_name;
                    drawModal.value.p1_name = drawModal.value.p2_name;
                    drawModal.value.p2_name = temp;
                };

                const submitMatchDraw = async () => {
                    const dm = drawModal.value;
                    const res = await fetch('/api/update-match-draw', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            match_id: dm.match.id,
                            p1_name: dm.p1_name,
                            p2_name: dm.p2_name
                        })
                    });
                    const data = await res.json();
                    if (!res.ok) {
                        alert(data.error || 'Loting opslaan mislukt.');
                        return;
                    }
                    drawModal.value.show = false;
                    await loadState();
                };

                const submitInlineMatchDraw = async (match, side, playerName) => {
                    const payload = {
                        match_id: match.id,
                        p1_name: side === 'p1_name' ? playerName : match.p1_name,
                        p2_name: side === 'p2_name' ? playerName : match.p2_name
                    };
                    const res = await fetch('/api/update-match-draw', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(payload)
                    });
                    const data = await res.json();
                    if (!res.ok) {
                        alert(data.error || 'Loting opslaan mislukt.');
                    }
                    await loadState();
                };

                const openOverrideModal = (m) => {
                    overrideModal.value = {
                        show: true,
                        match: m,
                        p1_legs: m.p1_legs || 0,
                        p2_legs: m.p2_legs || 0,
                        p1_avg: (m.stats && m.stats.p1 && m.stats.p1.avg) ? m.stats.p1.avg : '',
                        p2_avg: (m.stats && m.stats.p2 && m.stats.p2.avg) ? m.stats.p2.avg : '',
                        p1_180s: (m.stats && m.stats.p1 && m.stats.p1.s180) ? m.stats.p1.s180 : '',
                        p2_180s: (m.stats && m.stats.p2 && m.stats.p2.s180) ? m.stats.p2.s180 : '',
                        p1_hf: (m.stats && m.stats.p1 && m.stats.p1.hf) ? m.stats.p1.hf : '',
                        p2_hf: (m.stats && m.stats.p2 && m.stats.p2.hf) ? m.stats.p2.hf : ''
                    };
                };

                const submitMatchOverride = async () => {
                    const om = overrideModal.value;
                    await fetch('/api/match-override', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({
                            match_id: om.match.id,
                            p1_legs: om.p1_legs,
                            p2_legs: om.p2_legs,
                            p1_avg: om.p1_avg,
                            p2_avg: om.p2_avg,
                            p1_180s: om.p1_180s,
                            p2_180s: om.p2_180s,
                            p1_hf: om.p1_hf,
                            p2_hf: om.p2_hf
                        })
                    });
                    overrideModal.value.show = false;
                    loadState();
                };

                const isPlayable = (m) => {
                    return m.p1_name && !m.p1_name.startsWith('Winnaar') && m.p1_name !== 'TBD' && m.p1_name !== 'BYE' &&
                           m.p2_name && !m.p2_name.startsWith('Winnaar') && m.p2_name !== 'TBD' && m.p2_name !== 'BYE';
                };

                const assignBoard = (matchId, boardVal) => {
                    sendAction({
                        action: 'ASSIGN_BOARD',
                        match_id: matchId,
                        board: boardVal ? Number(boardVal) : null
                    });
                };

                const moveMatch = async (matchId, direction) => {
                    await sendAction({ action: 'MOVE_MATCH', match_id: matchId, direction });
                };

                const draggedMatchId = ref(null);
                const dragMatchStart = (matchId) => {
                    draggedMatchId.value = matchId;
                };
                const dropMatch = async (targetId) => {
                    if (draggedMatchId.value && draggedMatchId.value !== targetId) {
                        await sendAction({
                            action: 'MOVE_MATCH',
                            match_id: draggedMatchId.value,
                            target_id: targetId
                        });
                    }
                    draggedMatchId.value = null;
                };
                const setWriter = async (matchId, writerName) => {
                    await sendAction({ action: 'SET_WRITER', match_id: matchId, writer_name: writerName });
                };

                const calculatedPlayersPerPoule = computed(() => {
                    const total = (state.value && state.value.players) ? state.value.players.length : 0;
                    const poules = Number(form.value.num_poules) || 1;
                    if (total === 0) return 0;
                    const base = Math.floor(total / poules);
                    return total % poules === 0 ? String(base) : `${base}-${base + 1}`;
                });

                const calculatedTotalMatches = computed(() => {
                    const total = (state.value && state.value.players) ? state.value.players.length : 0;
                    const poules = Number(form.value.num_poules) || 1;
                    if (total === 0 || poules <= 0) return 0;
                    const baseSize = Math.floor(total / poules);
                    const rem = total % poules;
                    const mForSize = (n) => (n * (n - 1)) / 2;
                    return rem * mForSize(baseSize + 1) + (poules - rem) * mForSize(baseSize);
                });

                const poulePreview = computed(() => {
                    const total = Math.max(0, Number(state.value?.players?.length) || 0);
                    const poules = Math.max(1, Number(form.value.num_poules) || 1);
                    const names = Array.from({ length: poules }, (_, index) => String.fromCharCode(65 + index));
                    const counts = Object.fromEntries(names.map(name => [name, 0]));
                    let unassigned = 0;
                    state.value.players.forEach(player => {
                        if (counts[player.poule] !== undefined) counts[player.poule] += 1;
                        else unassigned += 1;
                    });
                    const priority = distributionMode.value === 'back_loaded' ? [...names].reverse() : names;
                    for (let index = 0; index < unassigned; index += 1) {
                        const target = priority.reduce((smallest, name) =>
                            counts[name] < counts[smallest] ? name : smallest, priority[0]);
                        counts[target] += 1;
                    }
                    return Array.from({ length: poules }, (_, index) => ({
                        name: String.fromCharCode(65 + index),
                        players: counts[String.fromCharCode(65 + index)],
                        bestOf: { 4: 7, 5: 5, 6: 3 }[counts[String.fromCharCode(65 + index)]] || 3
                    }));
                });

                const pouleDistributionSummary = computed(() => {
                    const poules = Number(form.value.num_poules) || 0;
                    if (poules <= 0) return 'Nog geen poules ingesteld.';
                    const sizes = poulePreview.value.map(poule => poule.players).filter(size => size > 0);
                    if (!sizes.length) return `${poules} poule${poules === 1 ? '' : 's'} komen er.`;
                    const min = Math.min(...sizes);
                    const max = Math.max(...sizes);
                    if (min === max) return `${poules} poule${poules === 1 ? '' : 's'} met ${min} man per poule.`;
                    return `${poules} poules: ${min}-${max} man per poule.`;
                });

                const pouleQualificationSizes = computed(() => {
                    const actualSizes = Object.values(state.value.standings || {})
                        .map(players => players.length)
                        .filter(size => size > 0);
                    const sizes = actualSizes.length
                        ? actualSizes
                        : poulePreview.value.map(poule => poule.players).filter(size => size > 0);
                    return [...new Set(sizes)].sort((a, b) => a - b);
                });

                watch(() => state.value?.standings, (standings) => {
                    Object.entries(standings || {}).forEach(([poule, players]) => {
                        if (qualificationByPoule.value[poule] === undefined) {
                            qualificationByPoule.value[poule] = players.length > 1 ? players.length - 1 : 1;
                        } else {
                            qualificationByPoule.value[poule] = Math.min(
                                players.length,
                                Math.max(1, Number(qualificationByPoule.value[poule]) || 1)
                            );
                        }
                    });
                }, { immediate: true, deep: true });

                const getPouleQualifiedCount = (pouleSize, pouleName) => {
                    const configured = Number(pouleName
                        ? qualificationByPoule.value[pouleName]
                        : qualificationByPoule.value[pouleSize]);
                    if (configured > 0) return Math.min(pouleSize, configured);
                    return qualifiedPerPoule.value;
                };

                const finishedFinal = computed(() => {
                    return (state.value.matches || []).find(match =>
                        match.stage === 'Finale' && match.status === 'finished' && match.winner
                    ) || null;
                });

                const minimumPouleSize = computed(() => {
                    const actualSizes = Object.values(state.value.standings || {})
                        .map(players => players.length)
                        .filter(size => size > 0);
                    const sizes = actualSizes.length
                        ? actualSizes
                        : poulePreview.value.map(poule => poule.players).filter(size => size > 0);
                    return sizes.length ? Math.min(...sizes) : 1;
                });

                const qualifiedPerPoule = computed(() => {
                    return Math.max(1, minimumPouleSize.value - Math.max(0, Number(secondaryPerPoule.value) || 0));
                });

                const normalizeSecondary = () => {
                    secondaryPerPoule.value = Math.min(
                        Math.max(0, minimumPouleSize.value - 1),
                        Math.max(0, Number(secondaryPerPoule.value) || 0)
                    );
                };

                const isPoulePlayerQualified = (poule, player, index) => {
                    const hasKnockoutPreview = (state.value.matches || []).some(match =>
                        match.poule === 'Knockout' && match.bracket_type === 'winnaars'
                    );
                    if (hasKnockoutPreview && Array.isArray(state.value.qualified_names)) {
                        return state.value.qualified_names.includes(player.name)
                            ? 'text-white font-bold bg-red-950/30'
                            : 'text-zinc-400';
                    }
                    const pouleSize = (state.value.standings?.[poule]?.length)
                        || poulePreview.value.find(item => item.name === poule)?.players
                        || 1;
                    return index < getPouleQualifiedCount(pouleSize, poule)
                        ? 'text-white font-bold bg-red-950/30'
                        : 'text-zinc-400';
                };

                const getSortedPouleStandings = () => {
                    return Object.keys(state.value.standings || {})
                        .sort((a, b) => a.localeCompare(b, 'nl', { numeric: true, sensitivity: 'base' }))
                        .map(poule => ({
                            poule,
                            players: state.value.standings[poule] || []
                        }));
                };

                const getPouleMatches = () => {
                    return (state.value.matches || [])
                        .filter(match => match.stage === 'Poule')
                        .sort((a, b) => (a.planned_board || 999) - (b.planned_board || 999) ||
                            (a.queue_order || 0) - (b.queue_order || 0) || a.id - b.id);
                };

                const getPouleMatchesFor = (poule) => {
                    return getPouleMatches().filter(match => match.poule === poule);
                };

                const openPouleDetail = (poule) => {
                    if (!poule || !state.value.standings?.[poule]) return;
                    selectedPouleDetail.value = String(poule);
                    pushAppNavigation('poule-detail', String(poule));
                };

                const closePouleDetail = () => {
                    if (history.state && history.state.app && history.state.view === 'poule-detail') {
                        history.back();
                    } else {
                        selectedPouleDetail.value = null;
                    }
                };

                const pouleDetailMatches = computed(() => {
                    if (!selectedPouleDetail.value) return [];
                    return getPouleMatchesFor(selectedPouleDetail.value);
                });

                const pouleDetailPlayers = computed(() => {
                    if (!selectedPouleDetail.value) return [];
                    return state.value.standings?.[selectedPouleDetail.value] || [];
                });

                const pouleDetailFinishedCount = computed(() =>
                    pouleDetailMatches.value.filter(match => match.status === 'finished').length
                );

                const pouleDetailProgress = computed(() => {
                    const total = pouleDetailMatches.value.length;
                    return total ? Math.round((pouleDetailFinishedCount.value / total) * 100) : 0;
                });

                const getPouleMatchStatus = (match) => {
                    if (match.status === 'finished') return 'Gespeeld';
                    if (match.status === 'active') return 'Live';
                    if (match.status === 'waiting') return 'Wachtend';
                    return 'Nog niet gespeeld';
                };

                const formatPouleAverage = (value) => {
                    const average = Number(value) || 0;
                    return average > 0 ? average.toFixed(2).replace('.', ',') : '-';
                };

                const getPoulePlayerAverage = (poule, playerName) => {
                    const matches = getPouleMatchesFor(poule).filter(match =>
                        match.status === 'finished' &&
                        (match.p1_name === playerName || match.p2_name === playerName)
                    );
                    if (!matches.length) return '-';
                    const average = matches.reduce((total, match) => {
                        const matchAverage = match.p1_name === playerName
                            ? match.p1_avg
                            : match.p2_avg;
                        return total + (Number(matchAverage) || 0);
                    }, 0) / matches.length;
                    return formatPouleAverage(average);
                };

                const getBoardQueues = () => {
                    const boardIds = Array.isArray(state.value?.boards) ? state.value.boards : [];
                    const queues = [{
                        board: 0,
                        label: 'Wachtrij',
                        matches: getPouleMatches()
                            .filter(match => match.status === 'waiting' || (match.status === 'queued' && !match.planned_board))
                            .sort((a, b) => (a.queue_order || 0) - (b.queue_order || 0) || a.id - b.id)
                    }, ...boardIds.map(board => ({
                        board,
                        label: `Baan ${board}`,
                        matches: []
                    }))];
                    getPouleMatches()
                        .sort((a, b) => (a.planned_board || 999) - (b.planned_board || 999) ||
                            (a.queue_order || 0) - (b.queue_order || 0) || a.id - b.id)
                        .forEach(match => {
                            const board = Number(match.planned_board);
                            const queue = queues.find(item => item.board === board);
                            if (queue) queue.matches.push(match);
                        });
                    return queues;
                };

                const getPouleBoard = (poule) => {
                    const match = getPouleMatchesFor(poule)[0];
                    return match && match.planned_board ? match.planned_board : '-';
                };

                const matchOnBoard = computed(() => {
                    if (!selectedBoard.value || !state.value || !state.value.matches) return null;
                    return state.value.matches.find(m => Number(m.board) === Number(selectedBoard.value) && (m.status === 'active' || m.status === 'finished')) || null;
                });

                const getMatchOnBoard = (boardNum) => {
                    if (!state.value || !state.value.matches) return null;
                    const boardMatches = state.value.matches.filter(m =>
                        Number(m.board) === Number(boardNum) ||
                        (['waiting', 'queued'].includes(m.status) && Number(m.planned_board) === Number(boardNum))
                    );
                    return boardMatches.find(m => m.status === 'active')
                        || boardMatches.find(m => m.status === 'finished')
                        || boardMatches.find(m => ['waiting', 'queued'].includes(m.status))
                        || null;
                };

                const getBracketRounds = (bracketType) => {
                    if (!state.value || !state.value.matches) return [];
                    const acceptedTypes = bracketType === 'winnaars'
                        ? ['winnaars', 'A', 'a', 'WINNAARS']
                        : ['verliezers', 'B', 'b', 'VERLIEZERS'];
                    const matches = state.value.matches.filter(m => acceptedTypes.includes(m.bracket_type));
                    if (!matches.length) return [];
                    
                    const order = ["1/32 Finale", "1/16 Finale", "1/8 Finale", "Kwartfinale", "Halve Finale", "Finale"];
                    const roundsMap = {};
                    matches.forEach(m => {
                        if (!roundsMap[m.stage]) roundsMap[m.stage] = [];
                        roundsMap[m.stage].push(m);
                    });
                    
                    return order.filter(stage => roundsMap[stage]).map(stage => ({
                        stageName: stage,
                        matches: roundsMap[stage].sort((a, b) => a.id - b.id)
                    }));
                };

                const getMaxBracketMatches = (bracketType) => {
                    const rounds = getBracketRounds(bracketType);
                    return rounds.reduce((maximum, round) => Math.max(maximum, round.matches.length), 1);
                };

                watch(() => state.value.matches, () => {
                    if (liveBracketType.value === 'verliezers' && getBracketRounds('verliezers').length === 0) {
                        liveBracketType.value = 'verliezers';
                    }
                    if (schemaBracketType.value === 'verliezers' && getBracketRounds('verliezers').length === 0) {
                        schemaBracketType.value = 'verliezers';
                    }
                });

                const appendNum = (num) => {
                    if (currentInput.value === '0') currentInput.value = '';
                    if (currentInput.value.length < 3) {
                        const nextVal = parseInt(currentInput.value + num);
                        if (nextVal <= 180) currentInput.value = nextVal.toString();
                    }
                };
                const clearInput = () => { currentInput.value = ''; };
                const backspaceInput = () => { currentInput.value = currentInput.value.slice(0, -1); };

                const sendAction = async (payload) => {
                    if (!canOperate.value) {
                        alert(connectionMessage.value);
                        return false;
                    }
                    try {
                        const tourId = selectedLiveTournamentId.value || (state.value && state.value.tournament_id) || '';
                        const bodyPayload = { ...payload };
                        if (tourId && !bodyPayload.tournament_id) {
                            bodyPayload.tournament_id = tourId;
                        }
                        if (payload.action === 'SCORE') {
                            const match = state.value.matches.find(item => item.id === payload.match_id);
                            if (
                                match &&
                                match.status === 'active' &&
                                match.match_started &&
                                match.current_turn === payload.player
                            ) {
                                const scoreColumn = payload.player === 1 ? 'p1_score' : 'p2_score';
                                const nextScore = match[scoreColumn] - payload.score;
                                if (nextScore === 0) {
                                    match.pending_checkout_player = payload.player;
                                    match.pending_checkout_throw_id = null;
                                    match.current_turn = 0;
                                } else if (nextScore >= 0 && nextScore !== 1) {
                                    match[scoreColumn] = nextScore;
                                    match.current_turn = payload.player === 1 ? 2 : 1;
                                } else if (nextScore < 0 || nextScore === 1) {
                                    match.current_turn = payload.player === 1 ? 2 : 1;
                                }
                            }
                        }
                        const url = tourId ? `/api/action?tournament_id=${tourId}` : '/api/action';
                        const res = await fetch(url, {
                            method: 'POST',
                            headers: { 'Content-Type': 'application/json' },
                            body: JSON.stringify(bodyPayload)
                        });
                        const data = await res.json();
                        if (data && data.settings) {
                            state.value = data;
                        } else if (!res.ok) {
                            if (data.error) alert(data.error);
                            await loadState();
                            return false;
                        }
                        return res.ok;
                    } catch (err) {
                        alert('De actie kon niet worden bevestigd. De actuele toernooistand wordt opnieuw geladen.');
                        await loadState();
                        return false;
                    }
                };

                const submitScore = () => {
                    if (!canOperate.value) return;
                    if (!matchOnBoard.value || matchOnBoard.value.status !== 'active' || !matchOnBoard.value.match_started || !matchOnBoard.value.current_turn) return;
                    const scoreVal = currentInput.value === '' ? 0 : parseInt(currentInput.value);
                    if (isNaN(scoreVal) || scoreVal < 0 || scoreVal > 180) return;
                    sendAction({
                        action: 'SCORE',
                        match_id: matchOnBoard.value.id,
                        player: matchOnBoard.value.current_turn,
                        score: scoreVal
                    });
                    currentInput.value = '';
                };

                const submitQuickScore = (val) => {
                    if (!canOperate.value) return;
                    if (!matchOnBoard.value || matchOnBoard.value.status !== 'active' || !matchOnBoard.value.match_started || !matchOnBoard.value.current_turn) return;
                    const scoreVal = parseInt(val);
                    if (isNaN(scoreVal) || scoreVal < 0 || scoreVal > 180) return;
                    sendAction({
                        action: 'SCORE',
                        match_id: matchOnBoard.value.id,
                        player: matchOnBoard.value.current_turn,
                        score: scoreVal
                    });
                    currentInput.value = '';
                };

                const switchTurn = () => {
                    if (!matchOnBoard.value || matchOnBoard.value.status !== 'active' || !matchOnBoard.value.match_started || !matchOnBoard.value.current_turn) return;
                    sendAction({ action: 'SWITCH_TURN', match_id: matchOnBoard.value.id });
                };

                const startMatch = () => {
                    if (!matchOnBoard.value || matchOnBoard.value.status !== 'active' || matchOnBoard.value.match_started) return;
                    sendAction({ action: 'START_MATCH', match_id: matchOnBoard.value.id });
                };

                const setBullWinner = (player) => {
                    if (
                        !matchOnBoard.value
                        || matchOnBoard.value.status !== 'active'
                        || !matchOnBoard.value.match_started
                        || matchOnBoard.value.pending_checkout_player
                        || matchOnBoard.value.bull_winner
                        || matchOnBoard.value.current_turn !== 0
                        || matchOnBoard.value.p1_legs !== 0
                        || matchOnBoard.value.p2_legs !== 0
                    ) return;
                    sendAction({ action: 'SET_BULL_WINNER', match_id: matchOnBoard.value.id, player });
                };

                const confirmCheckout = (darts) => {
                    if (!canOperate.value) return;
                    if (!matchOnBoard.value || matchOnBoard.value.status !== 'active' || !matchOnBoard.value.pending_checkout_player) return;
                    const match = matchOnBoard.value;
                    const player = match.pending_checkout_player;
                    const legColumn = player === 1 ? 'p1_legs' : 'p2_legs';
                    const legsNeeded = Math.floor((match.best_of || 7) / 2) + 1;
                    match.pending_checkout_player = null;
                    match.pending_checkout_throw_id = null;
                    match[legColumn] = (match[legColumn] || 0) + 1;
                    if (match[legColumn] >= legsNeeded) {
                        match.status = 'finished';
                        match.winner = player === 1 ? match.p1_name : match.p2_name;
                        match.p1_score = 0;
                        match.p2_score = 0;
                    } else {
                        const startScore = state.value.settings?.start_score || 501;
                        match.p1_score = startScore;
                        match.p2_score = startScore;
                        const nextStarter = match.leg_starter === 1 ? 2 : 1;
                        match.leg_starter = nextStarter;
                        match.current_turn = nextStarter;
                    }
                    sendAction({
                        action: 'CONFIRM_CHECKOUT',
                        match_id: matchOnBoard.value.id,
                        darts_used: darts
                    });
                };

                const undoLastThrow = () => {
                    if (!selectedBoard.value) return;
                    sendAction({ action: 'UNDO', board: Number(selectedBoard.value) });
                };

                const loadNextMatch = () => {
                    if (!selectedBoard.value) return;
                    sendAction({ 
                        action: 'NEXT_MATCH', 
                        board: Number(selectedBoard.value),
                        match_id: matchOnBoard.value ? matchOnBoard.value.id : null 
                    });
                };

                onMounted(() => {
                    const loadingDiv = document.getElementById('fallback-loading');
                    if (loadingDiv) loadingDiv.style.display = 'none';
                    applyTheme();
                    
                    const urlParams = new URLSearchParams(window.location.search);
                    const tabParam = urlParams.get('tab');
                    const pouleParam = urlParams.get('poule');
                    const boardParam = urlParams.get('board') || urlParams.get('tablet');
                    const tournamentParam = urlParams.get('tournament_id') || urlParams.get('tournament');
                    boardTokenFromLink.value = new URLSearchParams(window.location.hash.slice(1)).get('board-token') || '';
                    managerPairingClaim.value = new URLSearchParams(window.location.hash.slice(1)).get('pair') || '';
                    const cleanUrl = new URL(window.location.href);
                    cleanUrl.hash = '';
                    const pathParts = window.location.pathname.split('/').filter(Boolean);
                    const pathnameTab = pathParts[0] && pathParts[0].startsWith('tab=')
                        ? pathParts[0].substring(4).toLowerCase()
                        : (pathParts[0] === 'tab' ? (pathParts[1] || '').toLowerCase() : null);
                    const requestedTab = tabParam || pathnameTab;
                    
                    if (tournamentParam) {
                        selectedLiveTournamentId.value = Number(tournamentParam);
                    }
                    
                    if (boardParam) {
                        selectedBoard.value = Number(boardParam);
                        isLockedBoard.value = true;
                        document.documentElement.classList.add('tablet-mode');
                        document.body.classList.add('tablet-mode');
                        saveBoardToStorage();
                        tab.value = 'tablet';
                    } else if (requestedTab) {
                        tab.value = requestedTab;
                        const savedBoard = localStorage.getItem('darts_saved_board');
                        if (requestedTab === 'tablet' && savedBoard) {
                            selectedBoard.value = Number(savedBoard);
                            isLockedBoard.value = true;
                            document.documentElement.classList.add('tablet-mode');
                            document.body.classList.add('tablet-mode');
                        }
                    } else {
                        const savedBoard = localStorage.getItem('darts_saved_board');
                        if (savedBoard) selectedBoard.value = Number(savedBoard);
                    }

                    if (boardTokenFromLink.value) tab.value = 'tablet';

                    history.replaceState(
                        {
                            app: true,
                            view: pouleParam ? 'poule-detail' : 'tab',
                            tab: tab.value,
                            detailId: pouleParam || null
                        },
                        '',
                        cleanUrl.href
                    );
                    window.addEventListener('popstate', async (event) => {
                        const navigation = event.state;
                        if (
                            hasActiveBoardMatch() &&
                            (!navigation || !navigation.app || navigation.tab !== 'tablet')
                        ) {
                            history.pushState(
                                { app: true, view: 'tab', tab: 'tablet', detailId: null },
                                '',
                                appUrl('tablet')
                            );
                            return;
                        }
                        if (!navigation || !navigation.app) return;
                        handlingPopState = true;
                        tab.value = navigation.tab || 'live';
                        if (navigation.view === 'live-match' && navigation.detailId) {
                            liveMatchDetail.value = state.value.matches.find(
                                match => match.id === Number(navigation.detailId)
                            ) || null;
                        } else if (navigation.view === 'player-profile' && navigation.detailId) {
                            const res = await fetch(`/api/player-directory/${navigation.detailId}`);
                            selectedPlayerProfile.value = res.ok ? await res.json() : null;
                            selectedPlayerTournament.value = null;
                        } else if (navigation.view === 'poule-detail' && navigation.detailId) {
                            selectedPouleDetail.value = String(navigation.detailId);
                        } else {
                            closeOpenDetails();
                        }
                        handlingPopState = false;
                    });
                    navigationReady = true;
                    
                    loadState().then(async () => {
                        if (boardTokenFromLink.value) {
                            await authenticateBoard(boardTokenFromLink.value, true);
                            boardTokenFromLink.value = '';
                        } else if (tab.value === 'tablet') {
                            await loadBoardAuth();
                        }
                        if (pouleParam && state.value.standings?.[pouleParam]) {
                            tab.value = 'live';
                            Vue.nextTick(() => {
                                selectedPouleDetail.value = pouleParam;
                            });
                        }
                    });
                    loadAuth();
                    loadPlayerDirectory();
                    setupWs();
                    statePollTimer = window.setInterval(() => loadState(), 5000);
                    window.addEventListener('offline', () => {
                        connectionStatus.value = 'offline';
                        if (wsInstance) wsInstance.close();
                    });
                    window.addEventListener('online', () => {
                        connectionStatus.value = 'syncing';
                        setupWs();
                        loadState();
                    });
                    window.addEventListener('beforeunload', () => {
                        if (statePollTimer) window.clearInterval(statePollTimer);
                        if (wsReconnectTimer) window.clearTimeout(wsReconnectTimer);
                        if (wsHeartbeatTimer) window.clearInterval(wsHeartbeatTimer);
                        if (wsHeartbeatTimeout) window.clearTimeout(wsHeartbeatTimeout);
                        if (wsInstance) wsInstance.close();
                    }, { once: true });
                    loadLiveTournaments();

                    window.addEventListener('keydown', (e) => {
                        if (tab.value !== 'tablet' || !matchOnBoard.value || matchOnBoard.value.status !== 'active') return;
                        if (['INPUT', 'TEXTAREA', 'SELECT'].includes(document.activeElement?.tagName)) return;
                        if (e.key >= '0' && e.key <= '9') {
                            e.preventDefault();
                            appendNum(parseInt(e.key));
                        } else if (e.key === 'Backspace') {
                            e.preventDefault();
                            backspaceInput();
                        } else if (e.key === 'Escape' || e.key === 'Delete') {
                            e.preventDefault();
                            clearInput();
                        } else if (e.key === 'Enter') {
                            e.preventDefault();
                            submitScore();
                        }
                    });
                });

                return { tab, navOpen, connectionStatus, connectionMessage, canOperate, distributionMode, authUser, authError, loginForm, users, accountForm, profileForm, profileMessage, tournaments, newTournamentName, newTournamentMainName, newTournamentSeason, editingTournament, liveTournaments, selectedLiveTournamentId, boardTokenInput, boardAuthError, boardAuthorized, pairedDeviceAccess, authenticateBoard, logoutBoard, reopenTabletPairing, startTabletPairing, pairingDeviceToken, pairingQr, pairingStatus, managerPairingClaim, pairingTournamentId, pairingBoard, pairingManagerError, submitTabletPairing, dismissPairingPrompt, manualBracketSize, playerDirectory, selectedDirectoryPlayer, selectedPlayerProfile, selectedPlayerTournament, liveMatchDetail, finishedMatchDetail, selectedPouleDetail, openPouleDetail, closePouleDetail, pouleDetailMatches, pouleDetailPlayers, pouleDetailFinishedCount, getPouleMatchStatus, formatPouleAverage, getPoulePlayerAverage, login, logout, loadAuth, loadState, loadUsers, createAccount, updateAccount, loadTournaments, loadLiveTournaments, loadPlayerDirectory, loadPlayerProfile, openPlayerProfileByName, closePlayerProfile, selectTournament, selectLiveTournament, createTournament, editTournament, saveTournament, deleteTournament, openLiveMatch, closeLiveMatch, openFinishedMatch, closeFinishedMatch, liveSubTab, liveBracketType, schemaBracketType, state, form, newPlayer, selectedBoard, currentInput, qualifiedPerPoule, secondaryPerPoule, sendLosersToBracket, qualificationByPoule, pouleQualificationSizes, initialFormLoaded, isLockedBoard, selectedTheme, applyTheme, requestTabletAccess, drawModal, overrideModal, pouleDistributionSummary, finishedFinal, calculatedPlayersPerPoule, calculatedTotalMatches, poulePreview, minimumPouleSize, normalizeSecondary, getPouleQualifiedCount, isPoulePlayerQualified, getSortedPouleStandings, getPouleMatches, getPouleMatchesFor, getBoardQueues, getPouleBoard, matchOnBoard, getMatchOnBoard, getBracketRounds, getMaxBracketMatches, saveBoardToStorage, saveSettings, applyPreset, addPlayer, deletePlayer, updatePlayerPoule, updatePlayerSeed, clearDatabase, startPoules, startKnockoutDirect, createEmptyBracket, adjustExistingBracket, simPoules, setPouleFormat, setPouleQualification, setRoundFormat, setMatchFormat, startKnockout, confirmKnockout, simKnockout, simTournament, forceAssignBoards, canEditDraw, openDrawModal, swapDrawPlayers, submitMatchDraw, submitMatchOverride, isPlayable, assignBoard, moveMatch, dragMatchStart, dropMatch, setWriter, appendNum, backspaceInput, clearInput, submitScore, submitQuickScore, switchTurn, startMatch, setBullWinner, confirmCheckout, undoLastThrow, loadNextMatch };
            }
        }).mount('#app');
        };

        if (document.readyState === 'loading') {
            document.addEventListener('DOMContentLoaded', startVueApp);
        } else {
            startVueApp();
        }
