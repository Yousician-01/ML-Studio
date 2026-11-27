FROM nginxinc/nginx-unprivileged:stable-alpine
COPY deploy/container/nginx.conf /etc/nginx/conf.d/default.conf
USER 101:101
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=5s --start-period=15s --retries=3 \
    CMD ["wget", "-q", "-O", "/dev/null", "http://127.0.0.1:8080/ready"]
ENTRYPOINT ["nginx"]
CMD ["-g", "daemon off;"]
