FROM node:22-slim

WORKDIR /app

COPY package.json ./
COPY package-lock.json ./
RUN npm ci

COPY . .

EXPOSE 5175

CMD ["npm", "run", "dev"]
