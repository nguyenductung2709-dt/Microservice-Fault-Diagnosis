'use strict';

const $ = id => document.getElementById(id);
const locations = { downtown: [37.7749, -122.4194], union: [37.7879, -122.4075], waterfront: [37.7936, -122.3930] };
const state = { credentials: null, mode: 'search', hotels: [], selected: null, request: 0, detailRequest: 0, tab: 'overview', booking: false };
let map = null;
let markers = null;

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function notice(id, message, success = false) {
  const node = $(id);
  node.textContent = message;
  node.className = success ? 'notice success' : 'notice';
  node.hidden = !message;
}

async function api(path, params = {}, method = 'GET') {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 20000);
  try {
    const body = new URLSearchParams(params);
    const options = { method, signal: controller.signal };
    if (method === 'GET') path += '?' + body.toString();
    else options.body = body;
    const response = await fetch(path, options);
    const text = await response.text();
    if (!response.ok) {
      const error = new Error(text.trim() || 'Something went wrong. Please try again.');
      error.status = response.status;
      throw error;
    }
    return JSON.parse(text);
  } catch (error) {
    if (error.name === 'AbortError') throw new Error('This is taking longer than expected. Please try again.');
    if (error instanceof TypeError) throw new Error('Unable to reach the application. Check your connection and try again.');
    throw error;
  } finally {
    clearTimeout(timeout);
  }
}

function validDates(inDate, outDate) {
  const days = (new Date(outDate + 'T12:00:00Z') - new Date(inDate + 'T12:00:00Z')) / 86400000;
  return days > 0 && days <= 365;
}

function searchParams() {
  const coords = $('location').value === 'custom'
    ? [Number($('latitude').value), Number($('longitude').value)] : locations[$('location').value];
  if (!coords.every(Number.isFinite) || Math.abs(coords[0]) > 90 || Math.abs(coords[1]) > 180 ||
    ($('location').value === 'custom' && (!$('latitude').value || !$('longitude').value))) {
    throw new Error('Enter a latitude from −90 to 90 and a longitude from −180 to 180.');
  }
  return { lat: coords[0], lon: coords[1], inDate: $('check-in').value, outDate: $('check-out').value, number: $('rooms').value };
}

function emptyState(container, title, text) {
  container.replaceChildren();
  const box = element('div', 'empty-state');
  box.append(element('h3', '', title), element('p', '', text));
  container.append(box);
}

function buildingArt(index) {
  // A decorative illustration, not a photograph of the property.
  const wrapper = element('div', 'hotel-art ' + ['', 'sand', 'clay', 'blue'][index % 4]);
  wrapper.setAttribute('aria-hidden', 'true');
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 180 130');
  const shape = (tag, attrs) => {
    const node = document.createElementNS(svg.namespaceURI, tag);
    Object.entries(attrs).forEach(([key, value]) => node.setAttribute(key, value));
    svg.append(node);
  };
  const colors = ['#6d8266', '#aa9373', '#b58470', '#7e9c9e'];
  const color = colors[index % 4];
  shape('rect', { x: 37, y: 22, width: 106, height: 108, rx: 3, fill: color });
  shape('path', { d: 'M28 24 L90 0 L152 24 Z', fill: color });
  for (let y = 37; y < 100; y += 25) {
    for (let x = 51; x < 135; x += 27) shape('rect', { x, y, width: 13, height: 17, rx: 6, fill: '#f7f4e5', opacity: '.85' });
  }
  shape('path', { d: 'M79 130 V111 A11 11 0 0 1 101 111 V130', fill: '#f7f4e5' });
  wrapper.append(svg, element('span', 'city-label', 'SAN FRANCISCO'));
  return wrapper;
}

function hotelAddress(hotel) {
  const a = hotel.properties.address || {};
  return [a.streetNumber, a.streetName].filter(Boolean).join(' ');
}

function renderHotels() {
  const list = $('hotel-list');
  list.replaceChildren();
  $('results-count').textContent = `${state.hotels.length} ${state.hotels.length === 1 ? 'stay' : 'stays'}`;
  if (!state.hotels.length) {
    emptyState(list, 'A different date, a different adventure.', 'No stays matched your request. Try another location, fewer rooms, or different dates.');
  }
  state.hotels.forEach((hotel, index) => {
    const card = element('article', 'hotel-card');
    card.dataset.hotelId = hotel.id;
    const art = buildingArt(index);
    art.append(element('span', 'hotel-number', 'STAY ' + String(hotel.id).padStart(2, '0')));
    const body = element('div', 'hotel-card-body');
    body.append(element('h3', '', hotel.properties.name), element('p', 'address', hotelAddress(hotel) || 'San Francisco, California'));
    body.append(element('p', 'description', hotel.properties.description || 'A place to make yourself at home in San Francisco.'));
    const bottom = element('div', 'card-bottom');
    bottom.append(element('span', 'availability', state.mode === 'search' ? '● Available for your dates' : '⌖ Suggested for you'));
    const button = element('button', 'view-button', 'Explore stay ↗');
    button.setAttribute('aria-label', 'Explore ' + hotel.properties.name);
    button.addEventListener('click', () => openHotel(hotel));
    bottom.append(button);
    body.append(bottom);
    card.append(art, body);
    list.append(card);
  });
  if (!map) return;
  markers.clearLayers();
  const layer = L.geoJSON({ type: 'FeatureCollection', features: state.hotels }, {
    pointToLayer: (feature, latlng) => L.circleMarker(latlng, { radius: 7, fillColor: '#bc4d32', color: '#fff', weight: 2, fillOpacity: 1 }),
    onEachFeature: (hotel, marker) => {
      const popup = element('div', 'map-popup');
      const button = element('button', 'text-button', 'Explore stay ↗');
      button.addEventListener('click', () => openHotel(hotel));
      popup.append(element('strong', '', hotel.properties.name), element('span', '', hotelAddress(hotel)), button);
      marker.bindPopup(popup);
    }
  }).addTo(markers);
  if (state.hotels.length) map.fitBounds(layer.getBounds(), { padding: [35, 35], maxZoom: 14 });
}

async function loadHotels() {
  let params;
  try {
    params = searchParams();
    if (state.mode === 'search' && !validDates(params.inDate, params.outDate)) throw new Error('Check-out must be after check-in, with a stay of no more than 365 nights.');
  } catch (error) {
    notice('search-message', error.message);
    return;
  }
  const request = ++state.request;
  notice('search-message', '');
  $('hotel-list').setAttribute('aria-busy', 'true');
  $('hotel-list').classList.add('loading');
  $('search-button').disabled = true;
  $('results-count').textContent = 'Finding stays…';
  try {
    const data = state.mode === 'search' ? await api('/hotels', params)
      : await api('/recommendations', { lat: params.lat, lon: params.lon, require: $('recommendation').value });
    if (request !== state.request) return;
    state.hotels = data.features || [];
    // Database seed routines can produce duplicate records on restart.
    state.hotels = [...new Map(state.hotels.map(hotel => [String(hotel.id), hotel])).values()];
    renderHotels();
  } catch (error) {
    if (request !== state.request) return;
    state.hotels = [];
    if (markers) markers.clearLayers();
    $('results-count').textContent = 'Unable to load';
    emptyState($('hotel-list'), 'We couldn’t find your stays.', 'Try your search again in a moment.');
    notice('search-message', error.message);
  } finally {
    if (request === state.request) {
      $('hotel-list').setAttribute('aria-busy', 'false');
      $('hotel-list').classList.remove('loading');
      $('search-button').disabled = false;
    }
  }
}

function setMode(mode) {
  state.mode = mode;
  for (const value of ['search', 'recommend']) {
    const active = value === mode;
    $(value + '-mode').classList.toggle('active', active);
    $(value + '-mode').setAttribute('aria-pressed', String(active));
  }
  $('recommend-controls').hidden = mode !== 'recommend';
  $('recommend-note').hidden = mode !== 'recommend';
  $('results-title').textContent = mode === 'search' ? 'Places to settle in' : 'A few stays, just for you';
  loadHotels();
}

function setAccount() {
  const signedIn = Boolean(state.credentials);
  $('login-button').hidden = signedIn;
  $('logout-button').hidden = !signedIn;
  $('account-name').hidden = !signedIn;
  $('account-name').textContent = signedIn ? state.credentials.username : '';
}

function openLogin() {
  notice('login-message', '');
  $('password').value = '';
  $('login-dialog').showModal();
}

function signInPrompt(container, message) {
  emptyState(container, 'A little more with an account.', message);
  const button = element('button', 'button button-outline', 'Sign in to continue ↗');
  button.addEventListener('click', openLogin);
  container.firstChild.append(button);
}

async function login(event) {
  event.preventDefault();
  const credentials = { username: $('username').value.trim(), password: $('password').value };
  $('login-submit').disabled = true;
  notice('login-message', '');
  try {
    await api('/user', credentials, 'POST');
    state.credentials = credentials;
    $('password').value = '';
    setAccount();
    $('login-dialog').close();
    if ($('hotel-dialog').open) {
      notice('booking-message', 'You’re signed in. Review your dates and confirm your reservation.', true);
      if (state.tab !== 'overview') loadDetails();
    }
  } catch (error) {
    notice('login-message', error.message);
  } finally {
    $('login-submit').disabled = false;
  }
}

function openHotel(hotel) {
  state.selected = hotel;
  ++state.detailRequest;
  $('hotel-title').textContent = hotel.properties.name;
  const address = hotel.properties.address || {};
  $('hotel-address').textContent = [hotelAddress(hotel), address.city, address.state, address.postalCode].filter(Boolean).join(', ');
  $('hotel-description').textContent = hotel.properties.description || 'No description is available for this hotel.';
  $('hotel-phone').textContent = hotel.properties.phone_number ? 'Contact · ' + hotel.properties.phone_number : '';
  $('booking-in').value = $('check-in').value;
  $('booking-out').value = $('check-out').value;
  $('booking-rooms').value = $('rooms').value;
  notice('booking-message', '');
  selectTab('overview');
  document.querySelectorAll('.hotel-card').forEach(card => card.classList.toggle('selected', card.dataset.hotelId === String(hotel.id)));
  $('hotel-dialog').showModal();
}

function selectTab(tab) {
  state.tab = tab;
  ++state.detailRequest;
  document.querySelectorAll('.detail-tab').forEach(button => {
    const active = button.dataset.tab === tab;
    button.classList.toggle('active', active);
    button.setAttribute('aria-pressed', String(active));
  });
  ['overview', 'reviews', 'nearby'].forEach(value => $(value + '-panel').hidden = value !== tab);
  if (tab !== 'overview') loadDetails();
}

async function loadDetails() {
  const tab = state.tab;
  const container = $(tab === 'reviews' ? 'reviews-content' : 'nearby-content');
  if (!state.credentials) {
    signInPrompt(container, tab === 'reviews' ? 'Sign in to read what guests have shared.' : 'Sign in to discover places around this hotel.');
    return;
  }
  const request = ++state.detailRequest;
  const hotel = state.selected;
  const kind = $('attraction-type').value;
  container.replaceChildren(element('p', 'muted', 'Looking around…'));
  try {
    const data = await api(tab === 'reviews' ? '/review' : '/' + kind,
      { ...state.credentials, hotelId: hotel.id }, 'POST');
    if (request !== state.detailRequest || !state.credentials) return;
    container.replaceChildren();
    if (tab === 'reviews') {
      const reviews = [...new Map((data.reviews || []).map(review => [review.reviewId, review])).values()];
      if (!reviews.length) {
        emptyState(container, 'A story still to be written.', 'No guest reviews are available for this hotel.');
        return;
      }
      container.append(element('p', 'muted', `${reviews.length} guest ${reviews.length === 1 ? 'review' : 'reviews'}`));
      reviews.forEach(review => {
        const card = element('article', 'review-card');
        const heading = element('h4', '', review.name || 'Guest');
        heading.append(element('span', 'rating', '★ ' + Number(review.rating || 0).toFixed(1) + ' / 5'));
        card.append(heading, element('p', '', review.description || 'No comment provided.'));
        container.append(card);
      });
    } else {
      const ids = [...new Set(data.attractionIds || [])];
      const singular = { restaurants: 'Restaurant', museums: 'Museum', cinema: 'Cinema' }[kind];
      if (!ids.length) {
        emptyState(container, 'Nothing nearby just yet.', `No ${kind === 'cinema' ? 'cinemas' : kind} were found near this hotel in the demo collection.`);
        return;
      }
      container.append(element('p', 'muted', `${ids.length} nearby ${ids.length === 1 ? 'place' : 'places'}. This demo provides place IDs; names and descriptions are not available.`));
      const list = element('ul', 'place-list');
      ids.forEach(id => list.append(element('li', '', `${singular} · ${id}`)));
      container.append(list);
    }
  } catch (error) {
    if (request !== state.detailRequest) return;
    if (error.status === 401) {
      state.credentials = null;
      setAccount();
      signInPrompt(container, 'Please sign in again to continue.');
    } else {
      emptyState(container, 'We couldn’t load this right now.', error.message);
      const retry = element('button', 'text-button', 'Try again ↻');
      retry.addEventListener('click', loadDetails);
      container.firstChild.append(retry);
    }
  }
}

async function book(event) {
  event.preventDefault();
  if (state.booking) return;
  if (!state.credentials) {
    notice('booking-message', 'Sign in, then confirm your reservation.');
    openLogin();
    return;
  }
  const hotel = state.selected;
  const params = {
    ...state.credentials, hotelId: hotel.id,
    inDate: $('booking-in').value, outDate: $('booking-out').value,
    number: $('booking-rooms').value, customerName: $('guest-name').value.trim()
  };
  if (!params.customerName || !validDates(params.inDate, params.outDate)) {
    notice('booking-message', 'Enter a guest name and choose check-out after check-in (maximum 365 nights).');
    return;
  }
  state.booking = true;
  $('booking-submit').disabled = true;
  notice('booking-message', 'Confirming your stay…');
  try {
    await api('/reservation', params, 'POST');
    if (state.selected === hotel) notice('booking-message', `You’re booked! ${params.number} ${Number(params.number) === 1 ? 'room' : 'rooms'} at ${hotel.properties.name}, ${params.inDate} to ${params.outDate}, for ${params.customerName}.`, true);
    // Refresh availability without closing the confirmation.
    if (state.mode === 'search') loadHotels();
  } catch (error) {
    if (state.selected === hotel) notice('booking-message', error.message);
    if (error.status === 401) { state.credentials = null; setAccount(); }
  } finally {
    state.booking = false;
    $('booking-submit').disabled = false;
  }
}

$('search-form').addEventListener('submit', event => { event.preventDefault(); loadHotels(); });
$('location').addEventListener('change', () => $('custom-location').hidden = $('location').value !== 'custom');
$('search-mode').addEventListener('click', () => setMode('search'));
$('recommend-mode').addEventListener('click', () => setMode('recommend'));
$('recommendation').addEventListener('change', loadHotels);
$('login-button').addEventListener('click', openLogin);
$('login-form').addEventListener('submit', login);
$('demo-login').addEventListener('click', () => { $('username').value = 'Cornell_30'; $('password').value = '0000000000'; $('login-submit').focus(); });
$('logout-button').addEventListener('click', () => {
  state.credentials = null;
  ++state.detailRequest;
  setAccount();
  notice('booking-message', '');
  if ($('hotel-dialog').open && state.tab !== 'overview') loadDetails();
});
$('booking-form').addEventListener('submit', book);
$('attraction-type').addEventListener('change', loadDetails);
document.querySelectorAll('.detail-tab').forEach(button => button.addEventListener('click', () => selectTab(button.dataset.tab)));
document.querySelectorAll('[data-close]').forEach(button => button.addEventListener('click', () => $(button.dataset.close).close()));
$('hotel-dialog').addEventListener('close', () => ++state.detailRequest);
$('login-dialog').addEventListener('close', () => $('password').value = '');

if (typeof L !== 'undefined') {
  map = L.map('map').setView([37.7879, -122.4075], 13);
  markers = L.featureGroup().addTo(map);
  L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 19,
    attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
  }).addTo(map);
} else {
  const fallback = element('div', 'map-fallback', 'The map is unavailable. You can still explore every hotel in the list. Check your internet connection to load the map.');
  $('map').append(fallback);
}
loadHotels();
